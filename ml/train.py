"""Gate 3: a small CNN on the 3x8x8 encoding, scored on unseen rounds.

Architecture — deliberately small, and position-aware:
  conv 3x3, 3->16, ReLU
  conv 3x3, 16->16, ReLU, max-pool 2  -> 16 x 4 x 4
  flatten (256) -> dense 32, ReLU -> dense 3
No global pooling: *where* the near returns and warmth sit (bottom rows vs
top) is the seated/present signal, so the classifier keeps the layout.
No flips or shifts as augmentation, for the same reason.

    ml/.venv/bin/python ml/train.py            # leave-one-round-out CV
    ml/.venv/bin/python ml/train.py --final    # train on everything, export ONNX

Since the redo (2026-11-28, dataset.py): --train old|new|all picks the
training sessions, and --test new holds out only the six new-pose rounds, so
the three choices are scored on identical held-out data:

    ml/.venv/bin/python ml/train.py --train new --test new --seeds 3
    ml/.venv/bin/python ml/train.py --train all --test new --seeds 3
    ml/.venv/bin/python ml/train.py --train old --test new   # old model, new pose
    ml/.venv/bin/python ml/train.py --train new --final      # export

Training is fixed-recipe (epochs, learning rate, class weights chosen in
advance) so the held-out round is never used to tune anything.
"""

import argparse
import os
import sys
import time

import numpy as np
import torch
from torch import nn

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dataset import CLASSES, confusion, load_all, report, rounds  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results")
EPOCHS = 15
BATCH = 256
LR = 2e-3
SEED = 0


class Net(nn.Module):
    def __init__(self, k=len(CLASSES)):
        super().__init__()
        self.features = nn.Sequential(
            nn.Conv2d(3, 16, 3, padding=1), nn.ReLU(),
            nn.Conv2d(16, 16, 3, padding=1), nn.ReLU(),
            nn.MaxPool2d(2),
        )
        self.head = nn.Sequential(
            nn.Flatten(), nn.Linear(16 * 4 * 4, 32), nn.ReLU(), nn.Linear(32, k),
        )

    def forward(self, x):
        return self.head(self.features(x))


def fit(X, y, seed=SEED):
    torch.manual_seed(seed)
    np.random.seed(seed)
    net = Net()
    counts = np.bincount(y, minlength=len(CLASSES))
    weight = torch.tensor(len(y) / (len(CLASSES) * counts), dtype=torch.float32)
    loss_fn = nn.CrossEntropyLoss(weight=weight)
    opt = torch.optim.Adam(net.parameters(), lr=LR)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, EPOCHS)
    Xt, yt = torch.from_numpy(X), torch.from_numpy(y).long()
    for _ in range(EPOCHS):
        net.train()
        perm = torch.randperm(len(yt))
        for i in range(0, len(yt), BATCH):
            idx = perm[i : i + BATCH]
            opt.zero_grad()
            loss_fn(net(Xt[idx]), yt[idx]).backward()
            opt.step()
        sched.step()
    net.eval()
    return net


def predict(net, X):
    return probabilities(net, X).argmax(1)


def probabilities(net, X):
    with torch.no_grad():
        return torch.softmax(net(torch.from_numpy(X)), 1).numpy()


def cross_validate(d, seed=SEED, train_pose=("old", "new"), test_pose=None):
    pooled = np.zeros((len(CLASSES), len(CLASSES)), int)
    lines = [f"== CNN, leave-one-round-out, seed {seed}, train on {'+'.join(train_pose)}"
             + (f", held out: {test_pose} rounds" if test_pose else "")]
    allowed = np.isin(d["pose"], train_pose)
    oof = np.full(len(d["y"]), -1)
    oof_p = np.zeros((len(d["y"]), len(CLASSES)), np.float32)
    n_folds = 0
    for r, tr, te in rounds(d, test_pose):
        n_folds += 1
        t0 = time.time()
        tr = tr & allowed
        net = fit(d["X"][tr], d["y"][tr], seed=seed)
        prob = probabilities(net, d["X"][te])
        pred = prob.argmax(1)
        oof_p[te] = prob
        m = confusion(d["y"][te], pred)
        pooled += m
        bal = np.mean([m[i, i] / m[i].sum() for i in range(len(CLASSES))])
        lines.append(f"  held out {r:16s} accuracy {np.trace(m)/m.sum():6.1%}   "
                     f"balanced {bal:6.1%}   ({time.time()-t0:.0f} s)")
        # where the errors are, by session, for the write-up
        wrong = pred != d["y"][te]
        for s in sorted(set(d["session"][te])):
            ms = d["session"][te] == s
            if wrong[ms].mean() > 0.05:
                lines.append(f"      {s:34s} {wrong[ms].mean():6.1%} wrong of {ms.sum()}")
        oof[te] = pred
        print(f"  {r}: {np.trace(m)/m.sum():.1%}", flush=True)
    os.makedirs(os.path.join(HERE, "runs"), exist_ok=True)
    tag = "" if test_pose is None and train_pose == ("old",) else \
        f"_{'+'.join(train_pose)}_on_{test_pose or '+'.join(train_pose)}"
    np.save(os.path.join(HERE, "runs", f"cnn_cv_pred{tag}_seed{seed}.npy"), oof)
    np.save(os.path.join(HERE, "runs", f"cnn_cv_prob{tag}_seed{seed}.npy"), oof_p)
    lines.append("")
    lines.append(report(pooled, f"pooled over the {n_folds} held-out rounds (rows true, columns predicted):"))
    return "\n".join(lines), pooled


def export(d):
    net = fit(d["X"], d["y"])
    n_params = sum(p.numel() for p in net.parameters())
    path = os.path.join(OUT, "occupancy_cnn.onnx")
    dummy = torch.zeros(1, 3, 8, 8)
    torch.onnx.export(net, dummy, path, input_names=["input"], output_names=["logits"],
                      opset_version=13, dynamo=False)
    # reference input/output pairs for stedgeai validate
    rng = np.random.default_rng(0)
    idx = rng.choice(len(d["y"]), 300, replace=False)
    xs = d["X"][idx]
    with torch.no_grad():
        ys = net(torch.from_numpy(xs)).numpy()
    np.save(os.path.join(OUT, "val_inputs.npy"), xs)
    np.save(os.path.join(OUT, "val_outputs.npy"), ys)
    return path, n_params


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--seeds", type=int, default=1, help="repeat CV with seeds 0..N-1")
    ap.add_argument("--train", choices=("old", "new", "all"), default="old")
    ap.add_argument("--test", choices=("old", "new"), help="hold out only rounds of this pose")
    a = ap.parse_args()
    torch.set_num_threads(8)
    train_pose = ("old", "new") if a.train == "all" else (a.train,)
    if a.final:
        d = load_all(a.train)
    else:
        d = load_all("all" if (a.test and a.test != a.train) or a.train == "all" else a.train)
    os.makedirs(OUT, exist_ok=True)
    if a.final:
        path, n = export(d)
        print(f"exported {path}  ({n} parameters)")
    else:
        texts, stats = [], []
        for seed in range(a.seeds):
            text, m = cross_validate(d, seed, train_pose, a.test)
            print(text)
            texts.append(text)
            acc = np.trace(m) / m.sum()
            bal = np.mean([m[i, i] / m[i].sum() for i in range(len(CLASSES))])
            stats.append((acc, bal, m[2, 1], m[0, 2]))
        if a.seeds > 1:
            s = np.array(stats, float)
            summary = [f"== {a.seeds} seeds, pooled leave-one-round-out",
                       "seed   accuracy  balanced  present->seated  empty->present"]
            summary += [f"{i:4d}   {r[0]:8.2%}  {r[1]:8.2%}  {int(r[2]):15d}  {int(r[3]):14d}"
                        for i, r in enumerate(s)]
            summary.append(f"mean   {s[:,0].mean():8.2%}  {s[:,1].mean():8.2%}  "
                           f"{s[:,2].mean():15.0f}  {s[:,3].mean():14.0f}")
            summary.append(f"range  {s[:,0].min():.2%}-{s[:,0].max():.2%} accuracy, "
                           f"{s[:,1].min():.2%}-{s[:,1].max():.2%} balanced")
            texts.append("\n".join(summary))
            print(texts[-1])
        name = "cnn_cv.txt" if a.seeds == 1 else "cnn_cv_seeds.txt"
        if a.test or a.train != "old":
            name = name.replace(".txt", f"_{a.train}_on_{a.test or a.train}.txt")
        with open(os.path.join(OUT, name), "w") as f:
            f.write("\n\n".join(texts) + "\n")


if __name__ == "__main__":
    main()

# The MQTT -> InfluxDB / Modbus bridge. Run by stack/docker-compose.yml.
FROM python:3.12-slim
RUN pip install --no-cache-dir "paho-mqtt>=2.0"
COPY mqtt_bridge.py /app/mqtt_bridge.py
CMD ["python", "-u", "/app/mqtt_bridge.py"]

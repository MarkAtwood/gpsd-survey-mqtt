FROM python:3.11-slim

WORKDIR /app

RUN pip install --no-cache-dir paho-mqtt

COPY gpsd_survey_mqtt.py /app/

ENV MQTT_HOST=localhost \
    MQTT_PORT=1883 \
    GPSD_HOST=localhost \
    GPSD_PORT=2947 \
    DEVICE_ID=gps_survey \
    DEVICE_NAME="GPS Survey" \
    STATE_DIR=/var/lib/gpsd-survey

VOLUME /var/lib/gpsd-survey

ENTRYPOINT ["python3", "/app/gpsd_survey_mqtt.py"]

ARG BUILD_FROM=python:3.12-slim
FROM ${BUILD_FROM}

WORKDIR /opt/cast_to_sonos

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]

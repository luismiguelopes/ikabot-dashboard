# The dashboard image: Python with Flask already installed. The code is not copied in:
# docker-compose.yml mounts ./ikabot_gui (and the shared bot modules) at /gui, so editing
# app.py still only needs a restart. Rebuild only when requirements.txt changes.
FROM python:3.12-slim
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /gui
CMD ["python", "app.py"]

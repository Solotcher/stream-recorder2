# Linux Deployment Guide

Stream Recorder2는 **Python FastAPI** 기반으로 Windows/Linux 어디서든 동일하게 작동합니다.
상시 구동이 필요한 특성상 **AWS EC2, 라즈베리파이, NAS 등 Linux 환경 배포**를 권장합니다.

## Requirements

- Python 3.11+
- FFmpeg (system-wide)
- Streamlink
- Redis (for Celery queue)

## 1. Install System Packages (Ubuntu/Debian)

```bash
sudo apt update
sudo apt install -y ffmpeg redis-server
```

## 2. Setup Python Environment

```bash
# From project root
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 3. Configure Environment

```bash
cp .env.example .env
# Edit .env with your settings
# Minimum: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
nano .env
```

## 4. Run

### Development
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Production (systemd)
Create `/etc/systemd/system/stream-recorder.service`:
```ini
[Unit]
Description=Stream Recorder
After=network.target redis-server.service

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/stream-recorder
ExecStart=/opt/stream-recorder/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=10
Environment=REDIS_URL=redis://localhost:6379/0

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable stream-recorder
sudo systemctl start stream-recorder
```

### Celery Worker (if using async encoding)
```bash
celery -A app.worker.celery_app.celery_app worker --loglevel=info --pool=threads --concurrency=4
```

## 5. Network Security

### Firewall (UFW)
```bash
sudo ufw allow 8000/tcp
```

### VPN Access (Recommended)
Use WireGuard to securely access the dashboard without exposing ports:
- Install WireGuard on server: `sudo apt install wireguard`
- Use [wg-easy](https://github.com/wg-easy/wg-easy) for easy setup
- Connect from your PC/phone via WireGuard client
- Access dashboard via VPN internal IP

## 6. Docker Deployment

```bash
docker compose up -d --build
```

This starts 3 containers:
- `stream-recorder-app` - FastAPI web server
- `stream-recorder-redis` - Redis message broker
- `stream-recorder-celery` - Celery async worker

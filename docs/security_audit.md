# Security & Porting Audit Guide

Pre-deployment checklist for Stream Recorder2.

## Trigger

Run this audit **before** deploying or releasing any code changes.

## 1. OS Compatibility & File Permissions

- [ ] File paths use `os.path.join()` not hardcoded `\` or `/`
- [ ] Data directory (`data/`) has proper permissions (`chmod 600` for secrets)
- [ ] Cookie file permissions are restricted (`0o600`)
- [ ] No Windows-specific paths in production code
- [ ] Docker volumes mount correctly on Linux

## 2. Command Injection Prevention

- [ ] All subprocess calls use `shell=False` (default)
- [ ] No `shell=True` anywhere in production code
- [ ] User-provided URLs are escaped via `shlex.quote()`
- [ ] FFmpeg/Streamlink commands use argument lists, not string concatenation
- [ ] yt-dlp output templates are sanitized

## 3. Zombie Process Prevention

- [ ] Subprocess `.wait()` or `.communicate()` called in all code paths
- [ ] `try/finally` blocks ensure process cleanup on exception
- [ ] Process kill has timeout fallback (SIGTERM → SIGKILL)
- [ ] Child processes are tracked and killed recursively
- [ ] `atexit` handlers clean up background processes

## 4. Secret Management

- [ ] API keys use `enc:` prefix encryption (via `secret_manager.py`)
- [ ] `.env` file is in `.gitignore`
- [ ] No hardcoded tokens, passwords, or API keys
- [ ] `data/.env` has restricted file permissions

## 5. Network Security

- [ ] CORS origins are restricted (not `*` in production)
- [ ] API authentication is enabled (`API_KEY` set)
- [ ] Telegram bot token is stored encrypted
- [ ] Redis is bound to localhost (not exposed externally)

## Quick Check Command

```bash
# Find any shell=True usage
grep -rn "shell=True" app/
# Find hardcoded backslashes in paths
grep -rn '\\\\' app/*.py
# Find potential injection points
grep -rn "subprocess\." app/ | grep -v "communicate\|wait\|PIPE"
```

# ADR-001: Fernet 암호화 기반 .env 시크릿 관리

## 상태
적용 완료 (2026-07)

## 맥락
.env 파일에 TELEGRAM_BOT_TOKEN, API_KEY, RCLONE_REMOTE 등의 평문 secret이
파일 시스템에 노출되고 있었다. Git에 실수로 커밋되거나 파일 권한 미설정 시
크리덴셜 유출 위험이 있음.

## 결정
Python `cryptography.fernet` 라이브러리를 사용하여 대칭키 암호화를 적용한다.

- Fernet 키는 `data/.key` 파일에 저장, `os.chmod(0o600)`으로 권한 제한
- 암호화된 값은 `enc:<base64>` 형식으로 .env에 저장
- 평문 값이 `enc:`로 시작하지 않으면 passthrough (하위 호환성)
- `env_manager.update_env_file()`이 AUTOMATIC_SECRET_KEYS에 등록된 키를
  자동으로 암호화하여 저장
- 키 회전(`rotate_key`) 함수 제공

## 대안
- **python-dotenv + git-crypt**: 추가 의존성, 투명성 부족
- **Hashicorp Vault**: 너무 무거움, 단일 서버에 과잉
- **AWS Secrets Manager / GCP Secret Manager**: 클라우드 종속, 로컬 실행 불가

## 결과
- secret이 디스크에 암호화되어 저장됨
- `enc:` prefix로 암호화 여부를 즉시 식별 가능
- 키 분실 시 모든 secret 복구 불가 → `rotate_key()`로 키 교체 후 재암호화 필요

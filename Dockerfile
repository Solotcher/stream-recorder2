# Python 3.14 Slim 버전을 베이스로 사용 (No-GIL 환경 테스트 대비)
# deferred #23: 이동 태그에 digest 핀 — 업스트림 digest 갱신 시 전체 재빌드 폭발(11-16) 방지.
# 보안 패치는 수동 반영: docker buildx imagetools inspect python:3.14-slim 으로
# 새 digest 확인 후 아래 값을 갱신한다.
FROM python:3.14-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f

# OS의 시간대(Timezone) 설정 및 백그라운드 필수 의존성 추가
# unzip: Deno 설치 스크립트의 zip 압축 해제에 필요 (slim 이미지에는 미포함)
ENV TZ=Asia/Seoul
RUN apt-get update && apt-get install -y \
    ffmpeg \
    curl \
    git \
    tzdata \
    unzip \
    && rm -rf /var/lib/apt/lists/* \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# 작업 디렉토리 생성 및 지정
WORKDIR /app

# Deno 런타임 (yt-dlp PO 토큰 자동 발급용 — YTliveDeck 방식)
# 주의: deno.land/install.sh는 DENO_VERSION 환경변수를 읽지 않고 버전을
# 위치 인자로 받으며, dl.deno.land URL은 v 접두사를 요구한다
# (release-latest.txt 출력 형식과 동일). 핀 버전을 인자로 명시 전달해
# 빌드 재현성을 보장한다.
# unslop/deferred #22: COPY . . 앞에 두면 앱 코드 변경만으로도 이 레이어가
# 무효화되어 deno 재다운로드(최대 68분)가 매 배포마다 반복된다 —
# 의존성 설치 단계보다 앞에 배치해 코드 변경과 분리한다.
ENV DENO_VERSION=v2.9.7
RUN curl -fsSL https://deno.land/install.sh | sh -s -- -y --no-modify-path "$DENO_VERSION" \
    && mv /root/.deno/bin/deno /usr/local/bin/deno \
    && chmod +x /usr/local/bin/deno

# 파이썬 의존성 패키지 복사 및 캐시 지시
COPY requirements.txt .

# PIP 업그레이드 및 필수 라이브러리 설치
# (No-GIL 가상 환경이 아닌 Docker 전역 환경 활용)
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 프로젝트 전체 복사
COPY . .

# 비root 실행 — 컨테이너 침탈 시 피해 축소 (D-13).
# 바인드마운트(data/output/bin)는 Docker Desktop(Windows/macOS)에서
# 모든 컨테이너 사용자에게 쓰기 허용되며, Linux 호스트는 UID 1000 권장.
# --create-home: Deno(bgutil PO 토큰 생성)가 ~/.cache에 런타임 캐시를
# 써야 한다. 홈이 없으면 JSR 모듈 캐싱이 실패해 토큰 생성이 죽는다.
RUN useradd --system --uid 1000 --user-group --create-home appuser \
    && chown -R appuser:appuser /app
USER appuser

# FastAPI의 Uvicorn 웹 서버 기본 노출 포트
EXPOSE 8000

# 컨테이너 헬스 체크 (30초 간격으로 /api/health 확인)
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD curl -f http://localhost:8000/api/health/ready || exit 1

# 프로젝트 엔트리 포인트 (안정성 보장을 위해 표준 런타임 사용)
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

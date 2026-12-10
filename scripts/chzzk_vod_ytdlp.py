"""치지직 VOD 전용 yt-dlp 래퍼 — MPD 바이트범위 SegmentList 우회.

치지직 playback MPD는 <SegmentList><Initialization range="0-..."/></SegmentList>
형태(완성 fMP4 파일 + 바이트 범위)라 yt-dlp의 sourceURL 기반 파서가
KeyError('sourceURL')로 죽는다(2026.10.26 기준 업스트림 미수정, 실측).
MPD의 mp4 Representation <BaseURL>은 영상+음성이 동봉된 완성 파일 하나
(codecs="avc1...,mp4a...")이므로, 이를 포맷으로 승격해 yt-dlp 다운로더와
[download] 진행률 출력을 그대로 재사용한다 — vod_downloader의 진행률 파서는
변경이 없다.

사용: python chzzk_vod_ytdlp.py -o <출력템플릿> <치지직 VOD URL>
"""

from __future__ import annotations

import sys

NS = "{urn:mpeg:dash:schema:mpd:2011}"


def _to_int(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def formats_from_mpd(mpd_doc):
    """MPD 문서에서 video/mp4 Representation의 BaseURL을 yt-dlp 포맷으로 변환한다.

    video/mp4 렌디션은 영상+음성 동봉(codecs=avc1,mp4a)이므로 audio/mp4·mp2t
    렌디션은 제외한다. BaseURL이 없거나 http(s)가 아닌 항목도 제외한다.
    """
    formats = []
    for rep in mpd_doc.iter(NS + "Representation"):
        if (rep.get("mimeType") or "") != "video/mp4":
            continue
        base = rep.find(NS + "BaseURL")
        url = (base.text or "").strip() if base is not None else ""
        if not url.startswith(("http://", "https://")):
            continue
        codecs = [c for c in (rep.get("codecs") or "").split(",") if c]
        formats.append(
            {
                "format_id": rep.get("id") or "chzzk-mp4",
                "url": url,
                "ext": "mp4",
                "width": _to_int(rep.get("width")),
                "height": _to_int(rep.get("height")),
                "vcodec": codecs[0] if codecs else None,
                "acodec": codecs[1] if len(codecs) > 1 else "none",
                "protocol": "https",
            }
        )
    return formats


def _patched_parse_mpd_periods(self, mpd_doc, *args, **kwargs):
    """yt-dlp MPD 파싱을 통째로 대체 — BaseURL 승격 포맷만 반환한다."""
    return [{"formats": formats_from_mpd(mpd_doc), "subtitles": {}}]


def _apply_mpds_patch() -> None:
    import yt_dlp.extractor.common as common

    common.InfoExtractor._parse_mpd_periods = _patched_parse_mpd_periods


def _build_cookiejar(cookies: dict[str, str]):
    """저장된 chzzk 쿠키(dict)를 yt-dlp cookiejar로 변환한다(로그인 전용 VOD 대응)."""
    import http.cookiejar

    from yt_dlp.cookies import YoutubeDLCookieJar

    jar = YoutubeDLCookieJar()
    for name, value in cookies.items():
        jar.set_cookie(
            http.cookiejar.Cookie(
                0,
                name,
                value,
                None,
                False,
                ".naver.com",
                True,
                True,
                "/",
                False,
                False,
                None,
                False,
                None,
                None,
                {},
            )
        )
    return jar


def main(argv: list[str]) -> int:
    from yt_dlp import YoutubeDL

    # vod_downloader가 넘기는 인자는 -o <템플릿> <URL> 두 종류뿐이다.
    outtmpl = None
    url = None
    i = 0
    while i < len(argv):
        if argv[i] == "-o":
            outtmpl = argv[i + 1]
            i += 2
        else:
            url = argv[i]
            i += 1

    opts: dict = {"outtmpl": outtmpl, "newline": True, "noprogress": False, "quiet": False}
    try:
        from app.utils.cookie_manager import get_platform_cookies

        cookies = get_platform_cookies("chzzk")
        if cookies:
            opts["cookiejar"] = _build_cookiejar(cookies)
    except Exception:
        pass  # app 모듈이 없는 환경(단독 실행 등) — 쿠키 없이 진행

    _apply_mpds_patch()
    with YoutubeDL(opts) as ydl:
        return ydl.download([url])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

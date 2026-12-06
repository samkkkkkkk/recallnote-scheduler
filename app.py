import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    Request,
    build_opener,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

API_URL = os.environ["REVIEW_DIGEST_API_URL"]
SECRET = os.environ["REVIEW_DIGEST_CRON_SECRET"]
INTERVAL_SECONDS = int(os.environ.get("INTERVAL_SECONDS", "720"))

if INTERVAL_SECONDS <= 0:
    raise ValueError("INTERVAL_SECONDS는 양의 정수여야 합니다.")

MAX_CALLS_PER_RUN = 3
last_success_at: str | None = None

if urlsplit(API_URL).scheme != "https" or not SECRET.strip():
    raise ValueError("HTTPS API URL과 인증 비밀값을 확인하세요.")


class NoRedirect(HTTPRedirectHandler):
    """다른 주소로 인증 헤더가 전달되지 않도록 리다이렉트를 차단한다."""

    def redirect_request(
        self, *args: object, **kwargs: object
    ) -> None:
        return None


opener = build_opener(NoRedirect())


def dispatch() -> None:
    global last_success_at

    for attempt in range(1, MAX_CALLS_PER_RUN + 1):
        request = Request(
            API_URL,
            data=b"",
            headers={
                "Authorization": f"Bearer {SECRET}",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            # 기존 API 서버의 절전 해제 시간을 함께 고려한다.
            with opener.open(request, timeout=120) as response:
                result = json.load(response)

            if not isinstance(result, dict):
                raise ValueError("응답 형식 오류")

            pending = result.get("dmPending")
            failed = result.get("dmFailed")

            if type(pending) is not int or type(failed) is not int:
                raise ValueError("응답 필드 오류")

            last_success_at = datetime.now(UTC).isoformat()
            logging.info("발송 API 호출 성공")

            if failed > 0:
                logging.warning("DM 발송 실패 발생: API 서버 로그 확인 필요")

            if pending == 0:
                return

            logging.info("발송 대기 대상이 있어 추가 호출 예정")

        except HTTPError as error:
            logging.error("발송 API HTTP 오류: %s", error.code)

            # 인증·경로 오류 등은 다음 정기 실행 전에 설정을 확인한다.
            if error.code < 500 and error.code not in (408, 429):
                return

        except (URLError, OSError, ValueError):
            # URL·비밀값·응답 본문은 로그에 기록하지 않는다.
            logging.error("API 연결 또는 응답 처리 실패")

        if attempt < MAX_CALLS_PER_RUN:
            time.sleep(20)

    logging.warning("이번 실행의 호출 한도 도달: 다음 정기 실행에서 재확인")


def scheduler() -> None:
    while True:
        try:
            dispatch()
        except Exception:
            logging.error("스케줄러 작업 오류: 다음 정기 실행에서 재시도")

        # UTC 매시 0·12·24·36·48분에 맞춘다.
        delay = INTERVAL_SECONDS - time.time() % INTERVAL_SECONDS
        time.sleep(delay)


worker = threading.Thread(target=scheduler, daemon=True)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_error(404)
            return

        healthy = worker.is_alive()
        body = json.dumps(
            {
                "status": "ok" if healthy else "unavailable",
                "lastSuccessfulDispatchAt": last_success_at,
            }
        ).encode()


        self.send_response(200 if healthy else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        if self.path != "/health":
            self.send_error(404)
            return

        self.send_response(200 if worker.is_alive() else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()


    def log_message(self, format: str, *args: object) -> None:
        # 주기적인 헬스체크 접근 로그는 생략한다.
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    worker.start()
    logging.info("HTTP 서버와 스케줄러 시작")
    server.serve_forever()

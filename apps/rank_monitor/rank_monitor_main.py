# main.py
import json
import os
import sys
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html import escape, unescape
from zoneinfo import ZoneInfo
import requests

# 경로 기준: 이 파일(apps/rank_monitor) → 레포 루트/common
BASE_DIR = os.path.dirname(os.path.abspath(__file__))     # apps/rank_monitor
REPO_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))    # 레포 루트
sys.path.insert(0, os.path.join(REPO_ROOT, "common"))

# 토큰 발급 모듈 불러오기 (common/publish_auth_token.py)
from publish_auth_token import get_access_token


KST = ZoneInfo("Asia/Seoul")
RECORD_START_HOUR = 8   # 08:00
RECORD_END_HOUR = 20    # 20:00 (미포함)

SNAPSHOT_DIR = os.path.join(BASE_DIR, "daily_snapshot")

# 텔레그램 급등 알림 조건: 조회순위가 이 값 이상 상승 & 직전대비 등락율이 이 값 이상
RANK_JUMP_THRESHOLD = 5
SURGE_CHGR_THRESHOLD = 0.9

# 조회순위가 이 값 이내(상위)인 종목은 순위 상승폭과 무관하게
# 직전대비 등락율(SURGE_CHGR_THRESHOLD) 조건만 만족하면 알림을 보냄
TOP_RANK_ALERT_THRESHOLD = 2

# 같은 종목은 알림을 보낸 뒤 이 시간(초) 동안 다시 알리지 않음
ALERT_COOLDOWN_SECONDS = 60 * 60

# 장 시작 직후처럼 노이즈가 많아 알림을 보내지 않을 시간대 (시, 분) 구간들
NOTIFY_BLACKOUT_WINDOWS = [
    ((8, 0), (8, 1)),
    ((9, 0), (9, 1)),
]

# ── 미국주식 실시간 종목 조회 순위(usa01980) ──
# 판정 로직뿐 아니라 기록 시간·알림 제외 시간·일자 기준도 국내와 같다(한국시간).
US_SVC_TYPE = "B286"                   # 30초 누적(B281:1분, B282:10분, B283:1시간, B284:당일)
US_RANK_SIZE = 20                      # 국내와 같이 상위 20위로 비교
US_MIN_RANK_SIZE = 10                  # 응답이 이보다 적으면 비교 기준으로 쓰지 않음


# 토큰이 만료/무효화되어 재발급이 필요함을 나타내는 예외
class TokenExpiredError(Exception):
    pass


def now_kst():
    return datetime.now(KST)


# 한국시간 기준 08:00~20:00 기록 시간대(토, 일 제외)인지 확인하는 함수
def is_recording_hours(now):
    if now.weekday() >= 5:  # 5=토요일, 6=일요일
        return False
    return RECORD_START_HOUR <= now.hour < RECORD_END_HOUR


# 장 시작 직후 등 노이즈가 많은 시간대(NOTIFY_BLACKOUT_WINDOWS)인지 확인하는 함수
def is_notify_blackout(now):
    current = (now.hour, now.minute)
    return any(start <= current < end for start, end in NOTIFY_BLACKOUT_WINDOWS)


# .env 파일에서 지정한 key의 값을 읽어오는 함수
def load_env_value(key):
    env_file = os.path.join(REPO_ROOT, ".env")
    if not os.path.exists(env_file):
        return None
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip()
    return None


TELEGRAM_BOT_TOKEN = load_env_value("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = load_env_value("TELEGRAM_CHAT_ID")
# 네이버 검색 API(developers.naver.com) 키. 없으면 뉴스 첨부를 건너뛴다.
NAVER_CLIENT_ID = load_env_value("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET = load_env_value("NAVER_CLIENT_SECRET")
NEWS_WINDOW_MINUTES = 60
NEWS_MAX_ITEMS = 3


# 텔레그램으로 메시지를 전송하는 함수
def send_telegram_message(text, parse_mode=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[텔레그램] TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID가 설정되지 않아 메시지를 보내지 않습니다.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text}
    if parse_mode:
        payload.update(parse_mode=parse_mode, disable_web_page_preview=True)
    try:
        response = requests.post(url, json=payload)
        if response.status_code != 200:
            print(f"[텔레그램 에러] HTTP {response.status_code} - {response.text}")
    except Exception as e:
        print(f"[텔레그램 에러] 전송 중 예외 발생: {e}")


# 부호가 붙은 가격 문자열을 부호 없이 천단위 콤마로 포맷하는 함수
def format_price(price_str):
    try:
        value = abs(int(str(price_str).replace("+", "").replace("-", "")))
        return f"{value:,}"
    except (ValueError, TypeError):
        return str(price_str)


def is_complete_rank_snapshot(items, size=20):
    """고유 종목 size개와 1~size위가 모두 있는 응답만 비교 기준으로 사용한다."""
    if not isinstance(items, list) or size < 1 or len(items) != size:
        return False
    try:
        codes = [item.get("stk_cd") for item in items]
        ranks = [int(item.get("bigd_rank", 0)) for item in items]
        return all(isinstance(code, str) and code for code in codes) and len(set(codes)) == size and set(ranks) == set(range(1, size + 1))
    except (AttributeError, TypeError, ValueError):
        return False


def compute_rank_changes(curr_data, last_rank_by_code, size=20):
    """직전 정상 top-size와 비교. 신규 진입은 (size+1)-현재순위를 최소 상승폭으로 사용."""
    if not is_complete_rank_snapshot(curr_data, size):
        return {item.get("stk_cd", ""): None for item in (curr_data or []) if isinstance(item, dict)}
    has_previous = len(last_rank_by_code) == size and set(last_rank_by_code.values()) == set(range(1, size + 1))
    current = {item["stk_cd"]: int(item["bigd_rank"]) for item in curr_data}
    changes = {
        code: (last_rank_by_code.get(code, size + 1) - rank if has_previous else None)
        for code, rank in current.items()
    }
    # 사라진 종목의 오래된 순위를 남기지 않는다.
    last_rank_by_code.clear()
    last_rank_by_code.update(current)
    return changes


# 알림 대상 종목을 찾아내는 함수
# - 조회순위 상위(TOP_RANK_ALERT_THRESHOLD 이내) 종목: 직전대비 등락율 조건만 만족하면 알림
# - 그 외 종목: 조회순위 급등 + 직전대비 급등 조건을 동시에 만족해야 알림
def find_surge_alerts(curr_data, rank_changes):
    alerts = []
    for item in curr_data:
        code = item.get("stk_cd", "")
        rank = int(item.get("bigd_rank", 0) or 0)
        rank_chg = rank_changes.get(code)

        try:
            prev_chgr = float((item.get("prev_base_chgr") or "0").replace("+", ""))
        except ValueError:
            prev_chgr = 0.0

        # 조회순위 상위 종목은 순위 상승폭과 무관하게 직전대비 등락율만으로 알림
        if 0 < rank <= TOP_RANK_ALERT_THRESHOLD:
            if prev_chgr >= SURGE_CHGR_THRESHOLD:
                alerts.append(item)
            continue

        # 그 외 종목은 순위 급등과 직전대비 급등을 동시에 만족해야 알림
        if rank_chg is None:
            continue
        if rank_chg >= RANK_JUMP_THRESHOLD and prev_chgr >= SURGE_CHGR_THRESHOLD:
            alerts.append(item)

    return alerts


# 이미 최근(ALERT_COOLDOWN_SECONDS 이내)에 알림을 보낸 종목은 걸러내고,
# 실제로 알림을 보낼 종목만 남기며 그 시각으로 last_alert_time_by_code를 갱신하는 함수
def filter_alert_cooldown(alerts, last_alert_time_by_code, now):
    filtered = []
    for item in alerts:
        code = item.get("stk_cd", "")
        last_time = last_alert_time_by_code.get(code)
        if last_time is not None and (now - last_time).total_seconds() < ALERT_COOLDOWN_SECONDS:
            continue
        filtered.append(item)
        last_alert_time_by_code[code] = now

    return filtered


# 급등 종목 리스트를 하나의 텔레그램 메시지로 묶어서 전송하는 함수
_TAG = re.compile(r"<[^>]+>")
# 네이버 뉴스 검색 호출 방식: NAVER API HUB(네이버 클라우드 키) 우선, 개발자센터(Legacy) 키 대체.
# 인증 실패(401/403) 시 다른 방식을 시도하고, 성공한 방식을 기억해 다음부터 먼저 쓴다.
NEWS_ENDPOINTS = [
    ("https://naverapihub.apigw.ntruss.com/search/v1/news",
     "X-NCP-APIGW-API-KEY-ID", "X-NCP-APIGW-API-KEY"),
    ("https://openapi.naver.com/v1/search/news.json",
     "X-Naver-Client-Id", "X-Naver-Client-Secret"),
]
_news_endpoint_index = 0


# 네이버 뉴스 검색 API로 종목명이 들어간 최근 NEWS_WINDOW_MINUTES분 이내 기사를 최신순으로 반환.
# 키가 없으면 None(뉴스 줄 자체를 생략), 조회 실패 시에도 None으로 알림 발송은 막지 않는다.
def fetch_recent_news(name, now=None, window_minutes=NEWS_WINDOW_MINUTES, limit=NEWS_MAX_ITEMS):
    if not NAVER_CLIENT_ID or not NAVER_CLIENT_SECRET or not name:
        return None
    now = now or datetime.now(KST)
    params = {"query": f'"{name}"', "display": 100, "sort": "date"}
    global _news_endpoint_index
    order = NEWS_ENDPOINTS[_news_endpoint_index:] + NEWS_ENDPOINTS[:_news_endpoint_index]
    raw_items, errors = None, []
    for url, id_header, secret_header in order:
        try:
            response = requests.get(url, headers={id_header: NAVER_CLIENT_ID,
                                                  secret_header: NAVER_CLIENT_SECRET},
                                    params=params, timeout=5)
            if response.status_code in (401, 403):     # 이 방식의 키가 아님 → 다른 방식 시도
                errors.append(f"{url} {response.status_code} {response.text[:120]}")
                continue
            response.raise_for_status()
            raw_items = response.json().get("items") or []
            _news_endpoint_index = NEWS_ENDPOINTS.index((url, id_header, secret_header))
            break
        except Exception as e:
            errors.append(f"{url} {e}")
            break
    if raw_items is None:
        print(f"[뉴스 검색 실패] {name}: {' / '.join(errors)}")
        return None
    cutoff = now - timedelta(minutes=window_minutes)
    name_key = name.replace(" ", "").lower()
    news = []
    for raw in raw_items:
        try:
            published = parsedate_to_datetime(raw.get("pubDate", ""))
        except (TypeError, ValueError):
            continue
        if not (cutoff <= published <= now + timedelta(minutes=5)):
            continue
        title = unescape(_TAG.sub("", raw.get("title", ""))).strip()
        link = raw.get("link") or raw.get("originallink") or ""
        # 본문에만 잠깐 언급된 기사는 제외: 제목에 종목명이 있어야 한다(공백·대소문자 무시).
        if name_key not in title.replace(" ", "").lower():
            continue
        if title and link:
            minutes = max(0, int((now - published).total_seconds() // 60))
            news.append({"title": title, "link": link, "minutes_ago": minutes})
        if len(news) >= limit:
            break
    return news


def format_news_lines(news):
    if news is None:
        return []
    if not news:
        return [f"   📰 {NEWS_WINDOW_MINUTES // 60}시간 내 뉴스 없음"]
    return [f'   📰 <a href="{escape(n["link"])}">{escape(n["title"])}</a> ({n["minutes_ago"]}분 전)'
            for n in news]


def notify_surge_alerts(alerts, now=None):
    if not alerts:
        return

    lines = []
    for item in alerts:
        name = item.get("stk_nm", "")
        rank = item.get("bigd_rank", "")
        price = format_price(item.get("past_curr_prc", "0"))
        base_chgr = item.get("base_comp_chgr", "0.00")
        lines.append(escape(f"🟢 {rank}위 | {name} | {price}원 | {base_chgr}%"))
        lines.extend(format_news_lines(fetch_recent_news(name, now)))

    lines.extend(escape(line) for line in alert_rule_lines("(08:00, 09:00 직후엔 1분간 탐지스킵)"))
    send_telegram_message("\n".join(lines), parse_mode="HTML")


# 국내·미국 급등 알림 공통 안내 문구(탐지스킵 문구만 시장별로 다름)
def alert_rule_lines(blackout_text, size=20):
    return [
        "",
        f"(조회 {RANK_JUMP_THRESHOLD}위 이상 급등 & 직전비 +{SURGE_CHGR_THRESHOLD}% 상승)",
        f"(조회 {TOP_RANK_ALERT_THRESHOLD}위 이내는 직전비 +{SURGE_CHGR_THRESHOLD}%만으로 알림)",
        blackout_text,
        f"({size}위 밖 신규 진입은 최소 상승폭으로 판정)",
        "(1시간 간격 중복종목 알림생략)",
    ]


# 미국 달러 가격 문자열("1097.2200")을 "$1,097.22"로 포맷하는 함수
def format_usd(price_str):
    try:
        return f"${abs(float(str(price_str).replace(',', ''))):,.2f}"
    except (ValueError, TypeError):
        return str(price_str)


# 미국주식 급등 종목을 하나의 텔레그램 메시지로 묶어서 전송하는 함수
def notify_us_surge_alerts(alerts, size=US_RANK_SIZE):
    if not alerts:
        return

    lines = ["🇺🇸 미국주식 조회순위 급등"]
    for item in alerts:
        name = item.get("stk_nm", "")
        code = item.get("stk_cd", "")
        rank = item.get("bigd_rank", "")
        price = format_usd(item.get("past_curr_prc", "0"))
        base_chgr = item.get("base_comp_chgr", "+0.00")
        lines.append(f"🟢 {rank}위 | {name}({code}) | {price} | {base_chgr}%")

    lines.extend(alert_rule_lines("(08:00, 09:00 직후엔 1분간 탐지스킵)", size))
    send_telegram_message("\n".join(lines))


# 날짜(한국시간 기준)에 해당하는 스냅샷 파일 경로를 반환하는 함수
def snapshot_file_for(date, prefix="rank_snapshots"):
    return os.path.join(SNAPSHOT_DIR, f"{prefix}_{date.strftime('%Y-%m-%d')}.jsonl")


# 매 주기마다 조회한 전체 종목 스냅샷을 날짜별 JSONL 파일에 한 줄씩 추가 저장하는 함수
# (임계값을 나중에 바꿔가며 검증할 수 있도록 원본 데이터를 그대로 남긴다)
# 미국은 prefix='us_rank_snapshots'로 따로 저장한다(일자는 국내와 같이 한국시간).
def save_snapshot(now, curr_data, prefix="rank_snapshots", file_date=None):
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    record = {"timestamp": now.isoformat(), "items": curr_data}
    with open(snapshot_file_for(file_date or now, prefix), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# 실시간종목조회순위 API 호출 함수
def fn_ka00198(token, data):
    return _call_rank_api(token, data, "ka00198", "/api/dostk/stkinfo", "item_inq_rank")


# 미국주식 실시간 종목 조회 순위 API 호출 함수
def fn_usa01980(token, data):
    return _call_rank_api(token, data, "usa01980", "/api/us/rkinfo", "result_list")


# 키움 순위 API 공통 호출: 정상 응답 본문 반환, 실패 시 None, 토큰 만료 시 TokenExpiredError
def _call_rank_api(token, data, api_id, endpoint, list_key):
    host = "https://api.kiwoom.com"  # 실전투자
    url = host + endpoint

    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "authorization": f"Bearer {token}",
        "api-id": api_id,
    }

    try:
        response = requests.post(url, headers=headers, json=data, timeout=15)
        if response.status_code != 200:
            print(
                f"[조회 에러:{api_id}] HTTP {response.status_code} - {response.text}"
            )
            return None

        body = response.json()
        return_code = body.get("return_code")
        return_msg = body.get("return_msg") or ""
        item_count = len(body.get(list_key) or [])
        print(f"[응답 수신:{api_id}] return_code={return_code} item_count={item_count}")
        if return_code not in (None, 0):
            print(f"[조회 에러] return_code={return_code} return_msg={return_msg}")
            if "8005" in return_msg or "Token" in return_msg:
                raise TokenExpiredError(return_msg)
            return None
        return body
    except TokenExpiredError:
        raise
    except Exception as e:
        print(f"[조회 에러] 요청 중 예외 발생: {e}")
        return None


# 빈 응답(item_inq_rank가 없거나 비어있음) 시 짧게 대기 후 재시도하는 함수
def fetch_rank_list(token, data, max_retries=2, retry_delay=0.5):
    for attempt in range(max_retries + 1):
        response_data = fn_ka00198(token=token, data=data)
        items = (response_data or {}).get("item_inq_rank") or []
        if is_complete_rank_snapshot(items):
            return items
        if attempt < max_retries:
            print(f"[경고] 빈 응답 또는 불완전한 상위 20위 수신 (시도 {attempt + 1}/{max_retries + 1}) - {retry_delay}초 후 재시도")
            time.sleep(retry_delay)
    print("[경고] 재시도 후에도 데이터를 가져오지 못했습니다.")
    return None


# 미국 API의 '부호 + 부호 없는 등락률' 두 필드를 국내 형식의 부호 있는 문자열("+0.13")로 합치는 함수
def _signed_rate(sign, rate):
    try:
        value = abs(float(str(rate or "0").replace(",", "").replace("+", "").replace("-", "")))
    except ValueError:
        value = 0.0
    if str(sign or "").strip() == "-":
        value = -value
    return f"{value:+.2f}"


# usa01980 응답 항목을 국내(ka00198)와 같은 필드로 변환해 기존 판정 로직을 그대로 쓰게 하는 함수
# (원본 필드도 함께 남겨 스냅샷에서 확인할 수 있게 한다) 순위순 상위 size개만 반환.
def normalize_us_rank_items(raw_items, size=US_RANK_SIZE):
    items = []
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        try:
            rank = int(str(raw.get("rank") or "").strip())
        except ValueError:
            continue
        if not 1 <= rank <= size:
            continue
        items.append({
            **raw,
            "stk_cd": str(raw.get("stk_cd") or "").strip(),
            "stk_nm": str(raw.get("stk_nm") or "").strip(),
            "bigd_rank": str(rank),
            "past_curr_prc": raw.get("curr_pric", "0"),
            "base_comp_chgr": _signed_rate(raw.get("sign_for_gjga"), raw.get("diff_rate_for_gjga")),
            "prev_base_chgr": _signed_rate(raw.get("sign_for_prev"), raw.get("diff_rate_for_prev")),
        })
    items.sort(key=lambda item: int(item["bigd_rank"]))
    return items


# 미국 순위 조회: 정상(1~N위 연속, N>=US_MIN_RANK_SIZE) 응답만 반환, 빈/불완전 응답은 짧게 재시도
def fetch_us_rank_list(token, data, max_retries=2, retry_delay=0.5):
    for attempt in range(max_retries + 1):
        response_data = fn_usa01980(token=token, data=data)
        items = normalize_us_rank_items((response_data or {}).get("result_list"))
        if len(items) >= US_MIN_RANK_SIZE and is_complete_rank_snapshot(items, len(items)):
            return items
        if attempt < max_retries:
            print(f"[경고:미국] 빈 응답 또는 불완전한 순위 수신 (시도 {attempt + 1}/{max_retries + 1}) - {retry_delay}초 후 재시도")
            time.sleep(retry_delay)
    print("[경고:미국] 재시도 후에도 데이터를 가져오지 못했습니다.")
    return None


# 직전 대비 등락율이 threshold 이상인 종목만 순위변화와 함께 걸러서 출력하는 함수
def print_surge_items(curr_data, rank_changes, threshold=SURGE_CHGR_THRESHOLD,
                      format_price_text=lambda price: f"{price}원"):
    print(f"\n>>> 📈 [직전대비 +{threshold}% 이상 상승 종목] <<<")
    has_changes = False

    for item in curr_data:
        code = item["stk_cd"]
        name = item["stk_nm"]
        rank = int(item["bigd_rank"])
        price = item.get("past_curr_prc", "0")
        prev_chgr_str = item.get("prev_base_chgr", "0.00")

        # 직전 기준 대비 등락율을 실수(float)로 변환
        try:
            # 부호(+, -) 제거 후 float 변환
            chgr_val = float(prev_chgr_str.replace("+", ""))
        except ValueError:
            chgr_val = 0.0

        # 조건: 직전대비 등락율이 threshold 이상이어야 함
        if chgr_val < threshold:
            continue

        rank_chg = rank_changes.get(code)
        rank_chg_str = f"{rank_chg:+d}" if rank_chg is not None else "N/A"

        print(
            f" 🔥 {rank}위: {name}({code}) | 현재가: {format_price_text(price)} | 직전대비: +{chgr_val}% | 순위변화: {rank_chg_str}"
        )
        has_changes = True

    if not has_changes:
        print(f"직전대비 +{threshold}% 이상 상승한 종목 없음")


# 매 분 01초 혹은 31초가 될 때까지 대기하는 함수
def wait_until_next_cycle():
    while True:
        now = now_kst()
        if now.second == 1 or now.second == 31:
            break
        time.sleep(0.1)


# 시장별 설정: 기록 시간·알림 제외 시간·조회·스냅샷·알림 규칙. 판정 로직은 공통이다.
MARKET_CONFIGS = {
    "kr": {
        "label": "국내",
        "is_recording": is_recording_hours,
        "is_blackout": is_notify_blackout,
        "fetch": lambda token: fetch_rank_list(token=token, data={"qry_tp": "5"}),   # 30초 누적
        "session_date": lambda now: now.date(),
        "snapshot_prefix": "rank_snapshots",
        "notify": lambda alerts, size: notify_surge_alerts(alerts),
        "format_price_text": lambda price: f"{price}원",
    },
    "us": {
        "label": "미국",
        "is_recording": is_recording_hours,        # 국내와 같은 한국시간 평일 08:00~20:00
        "is_blackout": is_notify_blackout,         # 국내와 같은 08:00, 09:00 직후 1분
        "fetch": lambda token: fetch_us_rank_list(token=token, data={"svc_type": US_SVC_TYPE}),
        "session_date": lambda now: now.date(),   # 국내와 같은 한국시간 일자
        "snapshot_prefix": "us_rank_snapshots",
        "notify": lambda alerts, size: notify_us_surge_alerts(alerts, size),
        "format_price_text": format_usd,
    },
}


def new_market_state():
    return {"last_rank_by_code": {}, "last_rank_date": None, "last_alert_time_by_code": {}}


# 조회 결과 한 번을 처리: 스냅샷 저장 → 순위 변화 계산 → 급등 판정 → 쿨다운 → 텔레그램.
# 실제로 알림을 보낸 종목 목록을 반환한다.
def process_market_cycle(market, state, items, now):
    label = market["label"]
    if not items:
        print(f"[경고:{label}] 데이터를 정상적으로 가져오지 못했습니다.")
        return []

    session_date = market["session_date"](now)
    save_snapshot(now, items, market["snapshot_prefix"], session_date)

    size = len(items)
    if session_date != state["last_rank_date"]:
        state["last_rank_by_code"].clear()
        state["last_rank_date"] = session_date
    rank_changes = compute_rank_changes(items, state["last_rank_by_code"], size)
    print_surge_items(items, rank_changes, format_price_text=market["format_price_text"])

    alerts = find_surge_alerts(items, rank_changes)
    if market["is_blackout"](now):
        print(f"[텔레그램:{label}] 노이즈가 많은 시간대라 알림을 보내지 않습니다.")
        return []
    alerts = filter_alert_cooldown(alerts, state["last_alert_time_by_code"], now)
    market["notify"](alerts, size)
    return alerts


# 조회 중 토큰이 만료되면 한 번 재발급해 다시 조회한다. token_box의 토큰은 시장 간에 공유된다.
def fetch_with_token_refresh(market, token_box):
    label = market["label"]
    try:
        return market["fetch"](token_box["token"])
    except TokenExpiredError:
        print(f"[경고:{label}] 토큰이 만료되어 재발급합니다.")
        token_box["token"] = get_access_token()
        if not token_box["token"]:
            print(f"[경고:{label}] 토큰 재발급에 실패했습니다. 다음 주기에 다시 시도합니다.")
            return None
        try:
            return market["fetch"](token_box["token"])
        except TokenExpiredError:
            print(f"[경고:{label}] 재발급한 토큰도 거부되었습니다. 다음 주기에 다시 시도합니다.")
            return None


# 실행 구간
if __name__ == "__main__":
    print(">>> 실시간 종목 순위 변동 모니터링 시스템을 시작합니다. (국내·미국)")

    # 1. API 토큰 발급 받기
    token_box = {"token": get_access_token()}
    if not token_box["token"]:
        print("토큰 발급에 실패하여 모니터링을 시작할 수 없습니다.")
        sys.exit(1)

    print(
        f">>> 기록 시간대(국내·미국 공통): 한국시간 평일 {RECORD_START_HOUR:02d}:00 ~ {RECORD_END_HOUR:02d}:00"
    )
    print(
        ">>> 대기 중... 매 분 01초 / 31초가 되면 조회를 시작합니다. (Ctrl+C로 종료)"
    )

    states = {key: new_market_state() for key in MARKET_CONFIGS}
    was_recording_hours = True

    try:
        while True:
            # 어느 시장도 기록 시간대가 아니면 1분 간격으로만 확인하며 대기
            if not any(m["is_recording"](now_kst()) for m in MARKET_CONFIGS.values()):
                if was_recording_hours:
                    print("\n>>> 국내·미국 모두 기록 시간대가 아니므로 대기합니다.")
                    was_recording_hours = False
                time.sleep(60)
                continue
            was_recording_hours = True

            # 01초 또는 31초 정각이 될 때까지 대기
            wait_until_next_cycle()
            cycle_now = now_kst()

            for key, market in MARKET_CONFIGS.items():
                if not market["is_recording"](cycle_now):
                    continue
                print(f"\n==================================================")
                print(f"📊 [{market['label']} 실시간 종목 순위 조회] - {cycle_now.strftime('%Y-%m-%d %H:%M:%S')}")
                print(f"==================================================")
                # 한 시장의 예기치 못한 오류가 다른 시장 감시를 멈추지 않도록 시장별로 격리
                try:
                    items = fetch_with_token_refresh(market, token_box)
                    process_market_cycle(market, states[key], items, cycle_now)
                except Exception as e:
                    print(f"[에러:{market['label']}] 처리 중 예외 발생: {e}")

            # 중복 실행 방지
            time.sleep(2)

    except KeyboardInterrupt:
        print("\n>>> 사용자에 의해 모니터링이 종료되었습니다.")

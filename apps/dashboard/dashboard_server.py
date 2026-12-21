"""투자자별 순매수 추이 — 수집 + 화면 서버.

이 파일은 데이터 수집과 HTTP 서버를 담당하고, 화면(HTML/CSS/JS)은
같은 폴더의 index.html에 분리되어 있다. 서버는 index.html을 매 요청 시
읽어 서빙하므로, 화면만 고칠 때는 서버 재시작 없이 새로고침이면 된다.

  1) 백그라운드 스레드에서 KOSPI/KOSDAQ 둘 다 매분 조회해
     netprps_snapshots_{kospi|kosdaq}_YYYY-MM-DD.jsonl 에 분당 1줄씩 누적
  2) HTTP 서버로 화면(index.html)과 /api/netprps?mrkt=kospi|kosdaq(데이터)를 서빙
  3) 브라우저는 선택 시장을 매 분 fetch 하여 표/차트를 갱신(전체 리로드 없음)
     화면 상단 라디오로 KOSPI/KOSDAQ 전환

구성 파일:
  - dashboard_server.py : 수집 + API + 정적 서빙 (이 파일)
  - index.html      : 화면(표/차트/컨트롤)

분당 JSONL 컨벤션은 프로젝트의 rank_snapshots_*.jsonl 과 동일하다.

사용법:
    python apps/dashboard/dashboard_server.py                # 포트 8010, 수집+화면 (KOSPI/KOSDAQ 모두)
    python apps/dashboard/dashboard_server.py --port 8020
    python apps/dashboard/dashboard_server.py --loop 30      # 수집 간격(초) 지정
    python apps/dashboard/dashboard_server.py --reset        # 오늘자 누적 파일 삭제 후 시작
    python apps/dashboard/dashboard_server.py --no-collect   # 수집 없이 화면만 (이미 수집 중일 때)

옵션:
    --port PORT    서버 포트 (기본 8010)
    --no-collect   수집 스레드 없이 서버만 실행
    --loop [SEC]   수집 간격(초). 생략 시 60초
    --start HH     누적 시작 시각(시). 기본 8
    --end HH       누적 종료 시각(시). 기본 20
    --reset        오늘자 누적 파일(양 시장) 삭제 후 시작
"""
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import requests
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, parse_qs

# 서버 환경 시간대(UTC 등)와 무관하게 항상 한국시간(KST) 기준으로 동작
KST = timezone(timedelta(hours=9))


def now_kst():
    return datetime.now(KST)

PORT = 8010
BASE_DIR = os.path.dirname(os.path.abspath(__file__))          # apps/dashboard
REPO_ROOT = os.path.dirname(os.path.dirname(BASE_DIR))         # 레포 루트
DATA_DIR = os.path.join(BASE_DIR, 'daily_snapshot')            # 스냅샷 데이터 폴더
os.makedirs(DATA_DIR, exist_ok=True)
# 공용 모듈(common/publish_auth_token.py) import 경로 추가
sys.path.insert(0, os.path.join(REPO_ROOT, 'common'))

from publish_auth_token import get_access_token
from response_cache import ResponseCache

PUBLIC_CACHE = ResponseCache(os.path.join(DATA_DIR, 'public_cache'))

# 화면 표시 컬럼: (응답필드, 표시명, 색상) — 표/차트/체크박스 공통
# 순서/이름은 HTS 투자자 선택 화면과 유사하게(공통 항목 앞, ka10051 전용 항목 뒤)
COLUMNS = [
    ('ind_netprps', '개인', '#16a34a'),
    ('frgnr_netprps', '외국인', '#e5484d'),
    ('orgn_netprps', '기관계', '#f5820a'),
    ('sc_netprps', '금융투자', '#1e3a8a'),
    ('insrnc_netprps', '보험', '#0891b2'),
    ('invtrt_netprps', '투신', '#9333ea'),
    ('jnsinkm_netprps', '기타금융', '#eab308'),
    ('bank_netprps', '은행', '#0d9488'),
    ('endw_netprps', '연기금등', '#7c3aed'),
    ('samo_fund_netprps', '사모펀드', '#2563eb'),
    ('etc_corp_netprps', '기타법인', '#db2777'),
]

# 최초 로드시 기본으로 켜둘 투자자 (HTS 화면과 유사)
DEFAULT_SELECTED = ['frgnr_netprps', 'orgn_netprps', 'sc_netprps']

# 수집 대상 시장: key(파일/쿼리용), name/disp(표시), mrkt_tp+inds_cd(ka10051), idx_cd(ka20003 지수)
MARKETS = [
    {'key': 'kospi', 'name': 'KOSPI', 'disp': '코스피', 'mrkt_tp': '0', 'inds_cd': '001_AL', 'idx_cd': '001'},
    {'key': 'kosdaq', 'name': 'KOSDAQ', 'disp': '코스닥', 'mrkt_tp': '1', 'inds_cd': '101_AL', 'idx_cd': '101'},
]
MARKET_BY_KEY = {m['key']: m for m in MARKETS}

# 수집 스레드에 전달할 설정 (main에서 채움)
POLL_CONF = {'interval': 60, 'start_h': 8, 'end_h': 20}

# 스냅샷 보존 일수(=보존 파일 수): 다이제스트가 '직전 거래일 4개'를 참조하므로
# 여유를 둬 최근 8개 파일(=거래일 8일)을 유지 (주말/공휴일/수집 누락 대비)
KEEP_DAYS = 8

# 외국인 순매수 천단위 알림 대상 필드/단위
ALERT_FIELD = 'frgnr_netprps'   # 외국인 순매수
ALERT_STEP = 1000               # 이 값의 배수(천단위) milestone

# 시장별 알림 상태: 마지막으로 알린 1000 그리드 기준선(level). 일자 바뀌면 리셋.
# 기준선에서 한 칸(±ALERT_STEP) 이상 움직일 때만 알리고, 움직인 만큼 기준선을 따라 이동.
# → 상승 신고점(+1000,+2000…), 고점 후 되돌림(-1000,-2000…) 모두 잡고, 경계 진동은 무시.
_alert_state = {}   # mkey -> {'date','level'}


# ─────────────────────────── 텔레그램 알림 ───────────────────────────

def _load_env_value(key):
    """프로젝트 루트(.env)에서 key 값을 읽는다(실행 위치 무관)."""
    env_file = os.path.join(REPO_ROOT, '.env')
    if not os.path.exists(env_file):
        return None
    with open(env_file, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            if k.strip() == key:
                return v.strip()
    return None


TELEGRAM_BOT_TOKEN = _load_env_value('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHAT_ID = _load_env_value('TELEGRAM_CHAT_ID')


def send_telegram_message(text, *, parse_mode=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print('[텔레그램] 토큰/챗ID 미설정 — 전송 생략')
        return False
    url = f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage'
    payload = {'chat_id': TELEGRAM_CHAT_ID, 'text': text}
    if parse_mode:
        payload['parse_mode'] = parse_mode
    try:
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            print(f'[텔레그램 에러] HTTP {r.status_code} - {r.text}')
            return False
        return r.json().get('ok') is True
    except Exception as e:
        print(f'[텔레그램 에러] {e}')
        return False


def notify_server_started():
    timestamp = now_kst().strftime('%Y-%m-%d %H:%M:%S KST')
    send_telegram_message(f'🚀 Monitor 서버가 (재)시작되었습니다.\n시각: {timestamp}')


# ─────────────────────────── 데이터 수집 ───────────────────────────

def snapshot_path(market_key, date_str):
    """market_key: 'kospi'|'kosdaq', date_str: 'YYYY-MM-DD' -> JSONL 경로."""
    return os.path.join(DATA_DIR, f'netprps_snapshots_{market_key}_{date_str}.jsonl')


def columns_meta():
    return [{'key': k, 'name': n, 'color': c} for k, n, c in COLUMNS]


def fetch_row(token, base_dt, mrkt_tp='0', inds_cd='001_AL'):
    url = 'https://api.kiwoom.com/api/dostk/sect'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': 'N',
        'next-key': '',
        'api-id': 'ka10051',
    }
    data = {'mrkt_tp': mrkt_tp, 'amt_qty_tp': '0', 'base_dt': base_dt, 'stex_tp': '3'}
    resp = requests.post(url, headers=headers, json=data, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') != 0:
        raise RuntimeError(f"API 오류: {body.get('return_msg')}")
    rows = body.get('inds_netprps', [])
    target = next((r for r in rows if r.get('inds_cd') == inds_cd), None)
    if target is None and rows:
        target = rows[0]
    if target is None:
        raise RuntimeError('업종별 순매수 데이터가 비어 있습니다.')
    return target


def fetch_index(token, idx_cd):
    """ka20003(전업종지수)로 해당 종합지수 행을 조회."""
    url = 'https://api.kiwoom.com/api/dostk/sect'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': 'N',
        'next-key': '',
        'api-id': 'ka20003',
    }
    resp = requests.post(url, headers=headers, json={'inds_cd': idx_cd}, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') != 0:
        raise RuntimeError(f"지수 API 오류: {body.get('return_msg')}")
    rows = body.get('all_inds_idex', [])
    row = next((r for r in rows if r.get('stk_cd') == idx_cd), rows[0] if rows else None)
    if row is None:
        raise RuntimeError('전업종지수 데이터가 비어 있습니다.')
    return row


def fetch_program(token, stk_cd, amt_qty_tp='1', cont_yn='N', next_key=''):
    """ka90008(종목시간별프로그램매매추이) 한 페이지 조회.
    반환: (rows, 응답 cont-yn, 응답 next-key) — 연속조회에 사용."""
    url = 'https://api.kiwoom.com/api/dostk/mrkcond'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': cont_yn,
        'next-key': next_key,
        'api-id': 'ka90008',
    }
    data = {'amt_qty_tp': amt_qty_tp, 'stk_cd': stk_cd, 'date': now_kst().strftime('%Y%m%d')}
    resp = requests.post(url, headers=headers, json=data, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') != 0:
        raise RuntimeError(f"프로그램매매 API 오류: {body.get('return_msg')}")
    rows = body.get('stk_tm_prm_trde_trnsn', [])
    return rows, resp.headers.get('cont-yn', 'N'), resp.headers.get('next-key', '')


def fetch_rank(token, qry_tp='5'):
    """ka00198(실시간종목조회순위) — 조회수 상위 20종목."""
    url = 'https://api.kiwoom.com/api/dostk/stkinfo'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'api-id': 'ka00198',
    }
    resp = requests.post(url, headers=headers, json={'qry_tp': qry_tp}, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') not in (None, 0):
        raise RuntimeError(f"조회순위 API 오류: {body.get('return_msg')}")
    return body.get('item_inq_rank') or []


_token_cache = {'token': None}
_token_lock = threading.Lock()


def cached_token():
    with _token_lock:
        if not _token_cache['token']:
            _token_cache['token'] = get_access_token()
        return _token_cache['token']


_name_map = None


def _local_name(code):
    """폴백: 로컬 krx_listed_companies.json(있을 때만) 코드→회사명."""
    global _name_map
    if _name_map is None:
        m = {}
        path = os.path.join(REPO_ROOT, 'common', 'krx_listed_companies.json')
        try:
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
            for r in data:
                c = str(r.get('종목코드', '')).strip()
                if c and c != '000000':
                    m[c.zfill(6)] = r.get('회사명', '')
            print(f'[종목명맵(로컬)] 로드: {len(m)}개')
        except Exception as e:
            print(f'[종목명맵(로컬)] 없음/실패: {e}')
        _name_map = m
    return _name_map.get(code, '')


def stock_name(code):
    """종목코드→회사명. ka10099 API 맵 우선, 없으면 로컬 JSON 폴백."""
    stock_items()   # API 맵 로드 보장(하루 1회)
    n = (_stock_items.get('c2n') or {}).get(code)
    return n if n else _local_name(code)


def to_number(value):
    """부호 포함 문자열을 숫자로. 키움이 음수를 '--1'처럼 이중 부호로 주는 경우도 처리."""
    if value is None:
        return 0
    s = str(value).strip().replace(',', '').replace('+', '')
    neg = s.startswith('-')
    s = s.lstrip('-')          # 선행 '-' 모두 제거(이중 마이너스 대응)
    if not s:
        return 0
    try:
        n = int(s)
    except ValueError:
        try:
            n = float(s)
        except ValueError:
            return 0
    return -n if neg else n


def read_records(market_key, date_str):
    """해당 시장/일자 JSONL을 읽어 레코드 리스트로 반환."""
    path = snapshot_path(market_key, date_str)
    if not os.path.exists(path):
        return []
    records = []
    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def last_record(market_key, date_str):
    records = read_records(market_key, date_str)
    return records[-1] if records else None


def _init_alert_state(market_key, date_str):
    """기준값(last_v)을 그날 마지막 기록값으로 초기화(없으면 0).
    서버 재시작 시 과거 이력을 되풀이 알림하지 않고 현재 위치에서 이어감."""
    prev = last_record(market_key, date_str)
    last_v = int(prev.get(ALERT_FIELD, 0)) if prev else 0
    return {'date': date_str, 'last_v': last_v}


def check_move(st, cur_v):
    """직전 알림값(last_v) 대비 ALERT_STEP(1000억) 이상 움직였을 때만 신호 반환.
    반환: ('up'|'down', cur_v, diff) 또는 None. (기준값 갱신은 호출부에서 last_v=cur_v)"""
    diff = cur_v - st['last_v']
    if diff >= ALERT_STEP:
        return ('up', cur_v, diff)
    if diff <= -ALERT_STEP:
        return ('down', cur_v, diff)
    return None


# ── 지수 시가(당일 개장가) 돌파/이탈 알림 ──
# 시가는 ka20003엔 없으므로 ka20001(업종현재가) open_pric 사용. (market,date)별 캐시(장중 불변).
_open_cross_state = {}      # mkey -> {'date','side'}
_open_price_cache = {}      # (mkey, date) -> 시가(float)
OPEN_CROSS_EPS = 0.0003     # 0.03% 데드밴드(시가 경계 진동으로 인한 반복 알림 방지)


def fetch_index_open(token, mrkt_tp, idx_cd):
    """ka20001(업종현재가)에서 당일 시가(open_pric)를 조회. 없으면 None."""
    url = 'https://api.kiwoom.com/api/dostk/sect'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': 'N', 'next-key': '', 'api-id': 'ka20001',
    }
    resp = requests.post(url, headers=headers, json={'mrkt_tp': mrkt_tp, 'inds_cd': idx_cd}, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') not in (None, 0):
        raise RuntimeError(f"업종현재가 API 오류: {body.get('return_msg')}")
    op = to_number(body.get('open_pric'))
    return abs(op) if op else None


def get_index_open(market, date_str):
    """당일 지수 시가(ka20001 open_pric). (market,date)별 1회 조회 후 캐시."""
    key = (market['key'], date_str)
    if key not in _open_price_cache:
        try:
            op = fetch_index_open(cached_token(), market['mrkt_tp'], market['idx_cd'])
        except Exception as e:
            print(f"  {market['name']} 시가 조회 실패: {e}")
            op = None
        if op:
            _open_price_cache[key] = op
    return _open_price_cache.get(key)


def check_open_cross(market_key, date_str, open_px, idx):
    """지수(idx)가 시가(open_px)를 상향 돌파/하향 이탈하면 ('up'|'down', open, idx) 반환.
    데드밴드 밖으로 방향이 바뀔 때만 1회."""
    if not open_px or open_px <= 0:
        return None
    st = _open_cross_state.get(market_key)
    if st is None or st['date'] != date_str:
        st = {'date': date_str, 'side': None}
        _open_cross_state[market_key] = st
    if idx > open_px * (1 + OPEN_CROSS_EPS):
        side = 'up'
    elif idx < open_px * (1 - OPEN_CROSS_EPS):
        side = 'down'
    else:
        return None                      # 데드밴드 내 → 상태 유지, 알림 없음
    if side != st['side']:
        st['side'] = side
        return (side, open_px, idx)
    return None


def poll_once(token, market):
    """market(dict)에 대해 1회 조회하여 해당 시장 JSONL에 append. 토큰을 반환."""
    if token is None:
        token = get_access_token()
        if not token:
            # SystemExit는 except Exception을 통과해 수집 스레드를 조용히 끝내므로 일반 예외로 던진다.
            raise RuntimeError('접근 토큰 발급 실패(다음 분에 재시도). .env 설정을 확인해주세요.')

    now = now_kst()
    base_dt = now.strftime('%Y%m%d')       # API 요청용
    date_str = now.strftime('%Y-%m-%d')    # 파일/레코드용
    mkey = market['key']

    row = fetch_row(token, base_dt, mrkt_tp=market['mrkt_tp'], inds_cd=market['inds_cd'])

    record = {
        'date': date_str,
        't': now.strftime('%H:%M:%S'),
        'label': row.get('inds_nm') or market['inds_cd'],
    }
    for key, _name, _color in COLUMNS:
        record[key] = to_number(row.get(key))

    # 지수(ka20003): 09:00~15:40 에만 수집(1분봉 종가). cur_prc 등은 이미 소수점 포함 실제값
    if in_index_window(now):
        try:
            irow = fetch_index(token, market['idx_cd'])
            record['idx'] = abs(to_number(irow.get('cur_prc')))   # 하락 시 부호(-)로 오므로 절댓값(가격)
            record['flu'] = to_number(irow.get('flu_rt'))
            record['pred'] = to_number(irow.get('pred_pre'))
            record['sig'] = str(irow.get('pre_sig') or '')
            record['upl'] = to_number(irow.get('upl'))         # 상한 종목수
            record['rising'] = to_number(irow.get('rising'))   # 상승 종목수
            record['flat'] = to_number(irow.get('stdns'))      # 보합 종목수
            record['fall'] = to_number(irow.get('fall'))       # 하락 종목수
            record['lst'] = to_number(irow.get('lst'))         # 하한 종목수
        except Exception as e:
            print(f"  {market['name']} 지수 조회 실패: {e}")

    # 수집 시간대에는 값이 직전과 같아도 매분 기록해 시간축에 빈칸이 없도록 한다.
    # (같은 분에 중복 실행되어 이미 그 분이 기록된 경우에만 스킵)
    prev = last_record(mkey, date_str)
    if prev and prev.get('t', '')[:5] == record['t'][:5]:
        print(f"[{record['t']}] {market['name']} 같은 분 이미 기록(스킵)")
        return token

    # --- 외국인 순매수 milestone 알림 (파일 기록 전에 판정) ---
    # 직전 알림값(last_v) 대비 ±ALERT_STEP(1000억) 이상 움직였을 때만: 상승 🟢 / 하락 🔴
    st = _alert_state.get(mkey)
    if st is None or st['date'] != date_str:
        st = _init_alert_state(mkey, date_str)   # 이 시점 파일엔 현재 레코드 미포함
        _alert_state[mkey] = st

    cur_v = int(record[ALERT_FIELD])
    hit = check_move(st, cur_v)
    if hit:
        direction, level, steps = hit
        prev_v = int(st.get('last_v', cur_v))    # 직전 알림 때의 외국인 순매수 값
        st['last_v'] = cur_v
        head = '🟢' if direction == 'up' else '🔴'
        word = '상승' if direction == 'up' else '하락'
        send_telegram_message(f"{head} [{market['name']}] 외국인 순매수 {word}\n"
                              f"{record['t'][:5]}  현재 {cur_v:+,}억 (이전 {prev_v:+,}억)\n"
                              f"\n({ALERT_STEP:,}억 단위 변동 알림)")
        print(f"  → 텔레그램: {market['name']} {word} 현재 {cur_v:+,} (이전 {prev_v:+,})")

    # --- 지수 시가 돌파/이탈 알림 (지수가 있을 때만) ---
    if record.get('idx') is not None:
        open_px = get_index_open(market, date_str) or record['idx']   # 실제 시가(ka20001), 실패시 첫틱
        cross = check_open_cross(mkey, date_str, open_px, record['idx'])
        if cross:
            side, open_px, cur_px = cross
            head = '🟢' if side == 'up' else '🔴'
            word = '시가 돌파(상향)' if side == 'up' else '시가 이탈(하향)'
            send_telegram_message(f"{head} [{market['name']}] {word}\n"
                                  f"{record['t'][:5]}  시가 {open_px:,.2f} · 현재 {cur_px:,.2f}")
            print(f"  → 텔레그램: {market['name']} {word} 시가 {open_px:.2f} 현재 {cur_px:.2f}")

    with open(snapshot_path(mkey, date_str), 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, ensure_ascii=False) + '\n')

    n = len(read_records(mkey, date_str))
    print(f"[{record['t']}] {market['name']} 기록 · 누적 {n}개")
    return token


# KRX(코스피/코스닥) 정규 휴장일 — 이 날은 주말처럼 수집/다이제스트를 하지 않는다.
# 주말(토·일)은 weekday()로 자동 제외되므로 여기엔 '평일에 걸린 공휴일'만 넣으면 된다.
# ※ 매년 초 KRX 공지(연말 폐장일 포함) 보고 갱신할 것.
KR_MARKET_HOLIDAYS = frozenset({
    # 2026년 (총 17일)
    '2026-01-01',  # 신정
    '2026-02-16', '2026-02-17', '2026-02-18',  # 설날 연휴
    '2026-03-02',  # 삼일절 대체휴일(3/1 일)
    '2026-05-01',  # 근로자의 날
    '2026-05-05',  # 어린이날
    '2026-05-25',  # 부처님오신날 대체휴일(5/24 일)
    '2026-06-03',  # 전국동시지방선거
    '2026-07-17',  # 제헌절
    '2026-08-17',  # 광복절 대체휴일(8/15 토)
    '2026-09-24', '2026-09-25',  # 추석 연휴(9/26 토·27 일은 주말)
    '2026-10-05',  # 개천절 대체휴일(10/3 토)
    '2026-10-09',  # 한글날
    '2026-12-25',  # 성탄절
    '2026-12-31',  # 연말 폐장일
})


def is_market_holiday(now):
    """해당 일자가 KRX 휴장 공휴일이면 True(주말은 별도로 weekday()로 판단)."""
    return now.strftime('%Y-%m-%d') in KR_MARKET_HOLIDAYS


def in_collect_window(now, start_h, end_h):
    """평일(월~금) 08:00~20:00 안이면 True. 주말·공휴일은 항상 False."""
    if now.weekday() >= 5:          # 5:토, 6:일
        return False
    if is_market_holiday(now):      # 평일에 걸린 KRX 휴장 공휴일
        return False
    return start_h <= now.hour < end_h


def in_index_window(now):
    """지수(1분봉 종가) 수집 시간대: 09:00~15:40."""
    mins = now.hour * 60 + now.minute
    return 9 * 60 <= mins <= 15 * 60 + 40


# 장 시작(수집 시작 08시) 직전 대기 시간대: 07:00~08:00
# 이 구간엔 지수현황을 '오늘 대기' 상태로 표시(전일 종가 + 등락률 0 + 순매수 0 + 회색)
PREOPEN_START_HOUR = 7
MARKET_OPEN_HOUR = 8


def in_preopen_window(now):
    """평일 07:00~08:00(장 시작 전 대기 시간대)이면 True. 주말·공휴일 제외."""
    if now.weekday() >= 5:
        return False
    if is_market_holiday(now):
        return False
    return PREOPEN_START_HOUR <= now.hour < MARKET_OPEN_HOUR


def sleep_to_next_boundary(interval):
    """벽시계 경계(interval 배수, 예: 60초면 매 분 :00)까지 대기.
    epoch 초 기준이라 시간대와 무관하며, KST(+9:00)에서 60초 배수는 :00에 정렬된다."""
    now = time.time()
    target = (int(now // interval) + 1) * interval
    time.sleep(max(0.0, target - now))


# 매 거래일 이 시각에 KOSPI 외국인/기관 순매수 다이제스트를 텔레그램 전송
DIGEST_SLOTS = ('08:10', '08:20', '08:30', '08:47', '09:10', '09:20')
_digest_sent = set()   # 'YYYY-MM-DD HH:MM' — 중복 발송 방지


_WEEKDAYS = ('월', '화', '수', '목', '금', '토', '일')


def _netprps_upto(date_str, hhmm):
    """해당 일자에서 hhmm(HH:MM) 시각까지의 마지막 기록(그 시점까지의 누적)."""
    recs = [r for r in read_records('kospi', date_str) if r.get('t', '')[:5] <= hhmm]
    return recs[-1] if recs else None


def _prev_data_dates(before_str, count):
    """before_str(YYYY-MM-DD) '미만'이면서 KOSPI 스냅샷 파일이 있는 날짜를
    최근 순으로 count개 반환. 주말·공휴일(파일 없음)은 자동으로 건너뛴다."""
    prefix = 'netprps_snapshots_kospi_'
    dates = sorted(name[len(prefix):-len('.jsonl')]
                   for name in os.listdir(DATA_DIR)
                   if name.startswith(prefix) and name.endswith('.jsonl'))
    # 미만 + 공휴일 제외(연휴 중 실수로 만들어진 스냅샷 파일이 있어도 걸러낸다)
    dates = [d for d in dates if d < before_str and d not in KR_MARKET_HOLIDAYS]
    return list(reversed(dates))[:count]


def send_investor_digest(now, slot):
    """KOSPI 외국인/기관 순매수를 오늘·직전 거래일 2개의 '같은 시각(slot)까지 누적' 기준으로 전송.
    달력상 어제/그제가 아니라 '데이터가 있는 직전 거래일'을 쓰므로, 월요일이어도
    금·목요일 데이터가 나온다(주말/공휴일 자동 건너뜀)."""
    today = now.strftime('%Y-%m-%d')
    dates = [today] + _prev_data_dates(today, 4)   # 오늘 + 직전 거래일 4개(총 5일)
    lines = [f"🟩 {now.strftime('%H시%M분')} KOSPI 외국인, 기관, 합 매매동향"]
    for d in dates:
        dt = datetime.strptime(d, '%Y-%m-%d')
        lab = f"{dt.strftime('%m/%d')}({_WEEKDAYS[dt.weekday()]})"
        tail = ' (오늘)' if d == today else ''   # 오늘 일자는 오른편에 표시
        rec = _netprps_upto(d, slot)      # 각 날의 slot 시각까지 누적
        if not rec or rec.get('frgnr_netprps') is None:
            lines.append(f"{lab} : 데이터 없음{tail}")
        else:
            f = int(rec.get('frgnr_netprps', 0))
            o = int(rec.get('orgn_netprps', 0))
            lines.append(f"{lab} : {f:+,}억/{o:+,}억/{f + o:+,}억{tail}")
    send_telegram_message("\n".join(lines))
    print(f"  → 다이제스트 전송({slot})")


def maybe_send_digest(now):
    slot = now.strftime('%H:%M')
    if slot not in DIGEST_SLOTS:
        return
    key = now.strftime('%Y-%m-%d ') + slot
    if key in _digest_sent:
        return
    _digest_sent.add(key)
    try:
        send_investor_digest(now, slot)
    except Exception as e:
        print(f"  다이제스트 전송 실패: {e}")


def run_loop(interval=60, start_h=8, end_h=20):
    """평일 start_h~end_h 시간대에 매 경계(:00)에 맞춰 모든 시장을 poll_once (무한 루프)."""
    print(f'{interval}초 간격(정각 정렬) 자동 반복 누적 시작 '
          f'(평일 {start_h:02d}:00~{end_h:02d}:00, 주말 휴무, 최근 {KEEP_DAYS}일 보존)')
    prune_old_snapshots()   # 시작 시 1회 정리
    token = None
    idle_notified = False
    while True:
        # 어떤 예외도 수집 스레드를 죽이지 못하게 루프 전체를 보호(다음 분에 재시도)
        try:
            maybe_check_nasdaq_reversal(now_kst())   # 나스닥100선물 극점 반전 알림(24h)
            if in_collect_window(now_kst(), start_h, end_h):
                idle_notified = False
                for market in MARKETS:
                    try:
                        token = poll_once(token, market)
                    except Exception as e:
                        print(f"  {market['name']} 조회 실패: {e}")
                        token = None  # 토큰 만료 등 대비해 재발급
                collect_intraday_investors()       # 실제 변경된 잠정 수급만 일자별 기록
                maybe_send_digest(now_kst())       # 08:10 / 09:10 다이제스트
                prune_old_snapshots()              # 새 날짜 파일 생성 대비 정리
                sleep_to_next_boundary(interval)   # 다음 :00 까지 대기(드리프트 없음)
            else:
                if not idle_notified:
                    stamp = now_kst().strftime('%Y-%m-%d %H:%M:%S')
                    print(f'[{stamp}] 수집 시간대 밖 — 대기 중 '
                          f'(평일 {start_h:02d}:00~{end_h:02d}:00에 재개)')
                    idle_notified = True
                sleep_to_next_boundary(60)  # 시간대 밖에서는 매 분 :00에 확인
        except Exception as e:
            print(f"  [run_loop] 예기치 못한 오류(계속 진행): {e}")
            token = None
            sleep_to_next_boundary(60)


def prune_old_snapshots():
    """시장별로 가장 최근 KEEP_DAYS일만 남기고 이전 스냅샷 파일 삭제."""
    for m in MARKETS:
        prefix = f"netprps_snapshots_{m['key']}_"
        dates = sorted(name[len(prefix):-len('.jsonl')]
                       for name in os.listdir(DATA_DIR)
                       if name.startswith(prefix) and name.endswith('.jsonl'))
        for d in dates[:-KEEP_DAYS]:                 # 최근 KEEP_DAYS일 제외 나머지
            try:
                os.remove(snapshot_path(m['key'], d))
                print(f"  오래된 파일 삭제: {os.path.basename(snapshot_path(m['key'], d))}")
            except OSError:
                pass


def get_opt(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args) and not args[i + 1].startswith('--'):
            return args[i + 1]
    return default




# ─────────────────────────── HTTP 서버 ───────────────────────────

# 표시 기준 날짜가 새 날짜로 넘어가는 시각(시). 이 시각 전이면 전일을 기준으로 본다.
DISPLAY_ROLLOVER_HOUR = 6


def effective_date(now):
    """오전 DISPLAY_ROLLOVER_HOUR시 전이면 전일 날짜를 반환('YYYY-MM-DD')."""
    base = now
    if now.hour < DISPLAY_ROLLOVER_HOUR:
        base = now - timedelta(days=1)
    return base.strftime('%Y-%m-%d')


def records_for(market_key):
    """해당 시장의 기준일(06시 전이면 전일, 없으면 그 이하 가장 최근 일자) 레코드/일자를 반환."""
    ref_date = effective_date(now_kst())
    records = read_records(market_key, ref_date)
    date_str = ref_date
    if not records:
        prefix = f'netprps_snapshots_{market_key}_'
        dates = []
        for name in os.listdir(DATA_DIR):
            if name.startswith(prefix) and name.endswith('.jsonl'):
                d = name[len(prefix):-len('.jsonl')]
                if d <= ref_date:
                    dates.append(d)
        if dates:
            date_str = max(dates)
            records = read_records(market_key, date_str)
    return records, (date_str if records else None)


def build_payload(market_key):
    markets = [{'key': m['key'], 'name': m['name']} for m in MARKETS]
    if in_preopen_window(now_kst()):
        # 장 시작 전 대기: 전일 데이터 대신 빈 상태로 두고 클라이언트가 '대기 중' 표시
        return {
            'market': market_key, 'markets': markets,
            'date': now_kst().strftime('%Y-%m-%d'), 'label': '',
            'columns': columns_meta(), 'default_selected': DEFAULT_SELECTED,
            'points': [], 'preopen': True,
        }
    records, date_str = records_for(market_key)
    label = records[-1]['label'] if records else ''
    return {
        'market': market_key,
        'markets': markets,
        'date': date_str,
        'label': label,
        'columns': columns_meta(),
        'default_selected': DEFAULT_SELECTED,
        'points': records,
    }


def available_dates(market_key):
    """해당 시장의 저장된 일자 목록(오름차순)."""
    prefix = f'netprps_snapshots_{market_key}_'
    dates = []
    for name in os.listdir(DATA_DIR):
        if name.startswith(prefix) and name.endswith('.jsonl'):
            dates.append(name[len(prefix):-len('.jsonl')])
    return sorted(dates)


def idx_series(records):
    """지수 1분봉 종가 시계열 — 09:00~15:40 구간만. idx는 절댓값(가격)."""
    return [{'t': r['t'], 'idx': abs(r['idx'])} for r in records
            if r.get('idx') is not None and '09:00' <= r['t'][:5] <= '15:40']


# 나스닥100 선물(NQ=F) 등락률 — Yahoo Finance, 60초 캐시
_nasdaq_cache = {'ts': 0.0, 'data': None}
NASDAQ_TTL = 60


def get_nasdaq_future():
    """나스닥100 선물(NQ=F) 현재가/등락률(%). 60초 캐시, 실패 시 직전값(없으면 None)."""
    now = time.time()
    if _nasdaq_cache['data'] and now - _nasdaq_cache['ts'] < NASDAQ_TTL:
        return _nasdaq_cache['data']
    try:
        r = requests.get('https://query1.finance.yahoo.com/v8/finance/chart/NQ=F',
                         headers={'User-Agent': 'Mozilla/5.0'},
                         params={'interval': '1d', 'range': '1d'}, timeout=10)
        r.raise_for_status()
        m = r.json()['chart']['result'][0]['meta']
        price = m['regularMarketPrice']
        prev = m.get('chartPreviousClose') or m.get('previousClose')
        data = {'price': price, 'pct': (price / prev - 1) * 100, 'prev': prev,
                'quote_time': m.get('regularMarketTime')} if (price and prev) else None
        if data:
            _nasdaq_cache.update(ts=now, data=data)
        return _nasdaq_cache['data']
    except Exception as e:
        print(f'[나스닥선물] 조회 실패: {e}')
        return _nasdaq_cache['data']


# 해외 현물 지수: Yahoo의 당일 고가/저가를 전일 종가 대비 등락률로 표시.
_overseas_index_cache = {}


def get_overseas_index_display(symbol):
    now = time.time()
    cached = _overseas_index_cache.get(symbol, {})
    if cached.get('data') and now - cached.get('ts', 0) < 60:
        return cached['data']
    try:
        response = requests.get(
            'https://query1.finance.yahoo.com/v8/finance/chart/' + symbol,
            headers={'User-Agent': 'Mozilla/5.0'},
            params={'interval': '1d', 'range': '1d'}, timeout=10)
        response.raise_for_status()
        result = response.json()['chart']['result'][0]
        meta = result['meta']
        prev = meta.get('chartPreviousClose') or meta.get('previousClose')
        if not prev or prev <= 0:
            return cached.get('data')
        quote = result.get('indicators', {}).get('quote', [{}])[0]
        def extreme(field, aggregate):
            value = meta.get('regularMarketDay' + field.capitalize())
            values = [v for v in quote.get(field, []) if v is not None]
            return value if value is not None else (aggregate(values) if values else None)
        def pct(value):
            return (value / prev - 1) * 100 if value is not None else None
        data = {'cur': pct(meta.get('regularMarketPrice')),
                'low': pct(extreme('low', min)), 'high': pct(extreme('high', max)),
                'delay': meta.get('exchangeDataDelayedBy')}
        if data['cur'] is not None:
            _overseas_index_cache[symbol] = {'ts': now, 'data': data}
        return data
    except Exception as error:
        print(f'[해외지수 {symbol}] 조회 실패: {error}')
        return cached.get('data')


# ── 나스닥100선물 극점 반전 알림 (CME 17시: KST 동절기 08시/하절기 07시) ──
NASDAQ_REV_PCT = 0.5
NASDAQ_EXCHANGE_TZ = ZoneInfo('America/Chicago')
_nasdaq_rev_state = {}   # {'date','low','high','up_armed','down_armed'}


def _nasdaq_session_date(now):
    """CME 현지 17시 세션 시작일을 KST 날짜로 반환(DST 자동 반영)."""
    local = now.astimezone(NASDAQ_EXCHANGE_TZ)
    start = local.replace(hour=17, minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    return start.astimezone(KST).strftime('%Y-%m-%d')


def _nasdaq_current_session_quote(data, now):
    """지연 시세/통신 실패로 남은 전 세션 가격을 새 극점에 사용하지 않는다."""
    try:
        timestamp = float(data['quote_time'])
        quote_time = datetime.fromtimestamp(timestamp, timezone.utc)
        return timestamp <= now.timestamp() and _nasdaq_session_date(quote_time) == _nasdaq_session_date(now)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return False


def get_nasdaq_display():
    """나스닥100선물 현재/당일최저/당일최고의 전일종가 대비 등락률(%). 없으면 None."""
    data = get_nasdaq_future()
    if not data:
        return None
    prev = data.get('prev')
    st = _nasdaq_rev_state
    current = st.get('date') == _nasdaq_session_date(now_kst()) and _nasdaq_current_session_quote(data, now_kst())
    def pct(v):
        return (v / prev - 1) * 100 if (prev and v) else None
    return {'cur': data.get('pct'), 'low': pct(st.get('low')) if current else None,
            'high': pct(st.get('high')) if current else None}


def maybe_check_nasdaq_reversal(now):
    """당일 최저점 대비 +0.5% 상승(🟢) / 최고점 대비 -0.5% 하락(🔴) 시 텔레그램.
    새 최저/최고 갱신 시 반대 방향 감시 재무장 → 극점 반전마다 1회씩."""
    data = get_nasdaq_future()
    if not data or data.get('price') is None or not _nasdaq_current_session_quote(data, now):
        return
    price = data['price']
    sd = _nasdaq_session_date(now)
    st = _nasdaq_rev_state
    if st.get('date') != sd:      # 세션(CME 17시) 첫 시세 → 극점 리셋
        st.clear()
        st.update(date=sd, low=price, high=price, up_armed=True, down_armed=True)
        return
    if price < st['low']:
        st['low'] = price; st['up_armed'] = True      # 새 저점 → 상승 감시 재무장
    if price > st['high']:
        st['high'] = price; st['down_armed'] = True   # 새 고점 → 하락 감시 재무장
    up = (price / st['low'] - 1) * 100 if st['low'] else 0.0
    dn = (price / st['high'] - 1) * 100 if st['high'] else 0.0
    prev = data.get('prev')                       # 전일종가(등락률 기준)
    cur_pct = data.get('pct')                      # 현재가 전일대비 등락률
    current_pct = f"{cur_pct:+.2f}%" if cur_pct is not None else '-'
    if st.get('up_armed') and up >= NASDAQ_REV_PCT - 1e-9:
        st['up_armed'] = False
        low_pct = f"{(st['low'] / prev - 1) * 100:+.2f}%" if prev else '-'
        send_telegram_message(f"🟢 나스닥100선물 상승\n{now:%H:%M} 현재 {current_pct}(최저점 {low_pct})\n\n대비 +{up:.2f}%")
        print(f"  → 텔레그램: 나스닥선물 상승 +{up:.2f}%")
    if st.get('down_armed') and dn <= -NASDAQ_REV_PCT + 1e-9:
        st['down_armed'] = False
        high_pct = f"{(st['high'] / prev - 1) * 100:+.2f}%" if prev else '-'
        send_telegram_message(f"🔴 나스닥100선물 하락\n{now:%H:%M} 현재 {current_pct}(최고점 {high_pct})\n\n대비 {dn:.2f}%")
        print(f"  → 텔레그램: 나스닥선물 하락 {dn:.2f}%")


def build_summary():
    """코스피/코스닥 요약: 지수/등락률 + 개인·외국인·기관 순매수 + 지수 1분봉 종가 시계열(오늘+전거래일)."""
    out = []
    now = now_kst()
    preopen = in_preopen_window(now)          # 07~08시 장 시작 전 대기 상태
    for m in MARKETS:
        records, date_str = records_for(m['key'])
        last = records[-1] if records else {}
        # 지수/등락/종목현황은 idx가 있는 마지막 레코드(=최근 정규장 값) 기준 → 장 마감 후에도 마지막 수집 값 유지
        ir = next((r for r in reversed(records) if r.get('idx') is not None), {})
        # 전 거래일(현재 표시일보다 앞선 가장 최근 저장 일자) 시계열
        prev_records, prev_date = [], None
        if date_str:
            prevs = [d for d in available_dates(m['key']) if d < date_str]
            if prevs:
                prev_date = max(prevs)
                prev_records = read_records(m['key'], prev_date)

        today_series = idx_series(records)
        prev_series = idx_series(prev_records)
        # 오늘(표시일) 지수가 아직 없으면(07~08 대기 or 정규장 지수 시작 전) 대기 상태로 표시.
        # '데이터 수집 대기 중…' 대신 전일 종가 + (+0.00%) + 순매수 0 + 회색으로.
        if preopen or ir.get('idx') is None:
            prev_close = (today_series[-1]['idx'] if today_series
                          else (prev_series[-1]['idx'] if prev_series else None))
            gray_series = today_series if today_series else prev_series   # 직전 완료 세션 시계열
            # 순매수는 대기 중에도 '오늘' 값으로 갱신(07~08시엔 오늘 데이터가 없어 0)
            today_recs = read_records(m['key'], effective_date(now))
            iv = today_recs[-1] if today_recs else {}
            out.append({
                'key': m['key'], 'name': m['disp'], 'date': date_str, 'prev_date': prev_date,
                'idx': prev_close, 'flu': 0.0, 'sig': None, 'pred': None,
                'upl': 0, 'rising': 0, 'flat': 0, 'fall': 0, 'lst': 0,
                'ind': iv.get('ind_netprps', 0), 'frgnr': iv.get('frgnr_netprps', 0),
                'orgn': iv.get('orgn_netprps', 0),
                'series': [],                       # 오늘 데이터 없음(대기)
                'series_prev': gray_series,         # 전일 시계열(회색선)
                'preopen': True,
            })
            continue
        out.append({
            'key': m['key'], 'name': m['disp'], 'date': date_str, 'prev_date': prev_date,
            'idx': abs(ir['idx']), 'flu': ir.get('flu'),
            'sig': ir.get('sig'), 'pred': ir.get('pred'),
            'upl': ir.get('upl'), 'rising': ir.get('rising'), 'flat': ir.get('flat'),
            'fall': ir.get('fall'), 'lst': ir.get('lst'),
            'ind': last.get('ind_netprps'), 'frgnr': last.get('frgnr_netprps'),
            'orgn': last.get('orgn_netprps'),
            'series': today_series,
            'series_prev': prev_series,
            # 오늘 실제 시가(ka20001 open_pric) — 차트 시가선/색 기준. 당일에만.
            'open': _open_price_cache.get((m['key'], date_str)),
        })
    return {'markets': out}


def build_overseas_summary():
    return {'nasdaq': get_nasdaq_display(),
            'nikkei': get_overseas_index_display('^N225'),
            'taiwan': get_overseas_index_display('^TWII')}


def warm_public_data():
    jobs = [('rank', build_rank, 30),
            (WIDGET_RANK_KEY, build_widget_rank, WIDGET_RANK_TTL),
            ('amount:1', lambda: build_amount_rank(exclude_etf_etn=True), 30),
            ('prm:all:2', lambda: build_prm_upper('all', '2'), 5),
            ('overseas:' + _nasdaq_session_date(now_kst()), build_overseas_summary, 60)]
    while True:
        try:
            stock_items()       # NXT 종목 목록(하루 1회 로드) — 위젯 순위의 nxt 보정용
        except Exception as e:
            print(f'[종목목록] 사전 로드 실패: {e}')
        for key, loader, ttl in jobs:
            PUBLIC_CACHE.get(key, loader, ttl, wait=False)
        time.sleep(5)


def build_program(stk_cd, cont_yn='N', next_key='', amt_qty_tp='1'):
    """프로그램매매 한 페이지(최신 또는 연속조회 다음 페이지) + 다음 페이지 커서 반환.
    클라이언트가 '연속조회' 버튼으로 페이지를 직접 이어받는다."""
    # 금액(1): 백만원, 수량(2): 주 — 필드 선택
    net_f = 'prm_netprps_qty' if amt_qty_tp == '2' else 'prm_netprps_amt'
    chg_f = 'prm_netprps_qty_irds' if amt_qty_tp == '2' else 'prm_netprps_amt_irds'

    # 통합(SOR) 거래소 데이터로 조회: 6자리 코드에 '_AL' 부착
    base_cd = stk_cd.split('_')[0]
    api_cd = base_cd + '_AL'

    def run(tok):
        rows, c, nk = fetch_program(tok, api_cd, amt_qty_tp, cont_yn, next_key)
        pts = []
        for r in rows:
            tm = r.get('tm')
            if not tm:
                continue
            pts.append({'t': tm[:2] + ':' + tm[2:4], 'tm': tm,
                        'net': to_number(r.get(net_f)),
                        'chg': to_number(r.get(chg_f)),
                        'cur': abs(to_number(r.get('cur_prc'))),   # 현재가는 절댓값(하락 시 부호 -)
                        'flu': to_number(r.get('flu_rt'))})
        return pts, c, nk

    try:
        pts, c, nk = run(cached_token())
    except Exception:
        _token_cache['token'] = None                 # 토큰 만료 등 대비 1회 재시도
        pts, c, nk = run(cached_token())

    return {'stk_cd': base_cd, 'name': stock_name(base_cd),
            'series': pts, 'cont': c, 'next': nk}


def fetch_stock_list(token, mrkt_tp, max_pages=50):
    """ka10099(종목정보 리스트) — 시장의 전체 종목 [{code,name,...}] 반환.
    결과가 여러 페이지로 나뉘므로 연속조회(cont-yn/next-key)로 끝까지 읽는다.
    (첫 페이지만 읽으면 뒤쪽 코스닥 종목의 이름·NXT 여부가 빠진다.)"""
    url = 'https://api.kiwoom.com/api/dostk/stkinfo'
    rows, cont, cursor, seen = [], 'N', '', set()
    for _ in range(max_pages):
        headers = {
            'Content-Type': 'application/json;charset=UTF-8',
            'authorization': f'Bearer {token}',
            'cont-yn': cont, 'next-key': cursor,
            'api-id': 'ka10099',
        }
        resp = requests.post(url, headers=headers, json={'mrkt_tp': mrkt_tp}, timeout=20)
        resp.raise_for_status()
        body = resp.json()
        if body.get('return_code') not in (None, 0):
            raise RuntimeError(f"종목목록 API 오류: {body.get('return_msg')}")
        rows += body.get('list') or []
        cursor = resp.headers.get('next-key', '')
        if resp.headers.get('cont-yn', 'N').upper() != 'Y' or not cursor or cursor in seen:
            break
        seen.add(cursor); cont = 'Y'
        time.sleep(0.2)
    return rows


# 종목명↔코드 맵 캐시(하루 단위) — ka10099로 코스피/코스닥 전체 수집
_stock_items_lock = threading.Lock()
_stock_items = {'date': None, 'items': None}   # items: [(code, name), ...]


def stock_items():
    with _stock_items_lock:
        return _load_stock_items()


def _load_stock_items():
    today = now_kst().strftime('%Y-%m-%d')
    if _stock_items['items'] is None or _stock_items['date'] != today:
        items, c2n, nxt_codes = [], {}, set()
        try:
            tok = cached_token()
            for mrkt in ('0', '10'):          # 0:코스피, 10:코스닥 (ka10099 시장구분)
                for r in fetch_stock_list(tok, mrkt):
                    c = (r.get('code') or '').strip()[:6]
                    n = (r.get('name') or '').strip()
                    if c and n:
                        items.append((c, n)); c2n[c] = n
                        if str(r.get('nxtEnable') or '').strip().upper() == 'Y':
                            nxt_codes.add(c)
            print(f'[종목목록] ka10099 로드: {len(items)}개')
        except Exception as e:
            print(f'[종목목록] ka10099 로드 실패: {e}')
        if items:
            _stock_items['items'] = items
            _stock_items['c2n'] = c2n
            _stock_items['nxt_codes'] = nxt_codes
            _stock_items['date'] = today
    return _stock_items['items'] or []


def nxt_tradable_codes():
    """ka10099의 NXT 거래 가능 여부(nxtEnable)를 사용한다."""
    stock_items()
    return _stock_items.get('nxt_codes', set())


def _pick(items, q):
    for c, n in items:
        if n == q:
            return {'code': c, 'name': n}
    starts = [(c, n) for c, n in items if n.startswith(q)]
    if starts:
        starts.sort(key=lambda x: len(x[1]))
        return {'code': starts[0][0], 'name': starts[0][1]}
    contains = [(c, n) for c, n in items if q in n]
    if contains:
        contains.sort(key=lambda x: len(x[1]))
        return {'code': contains[0][0], 'name': contains[0][1]}
    return None


def search_stock(q):
    """종목명(부분)으로 종목코드 검색 — ka10099 종목목록 사용(정확→시작→포함).
    API 실패 시 로컬 krx_listed_companies.json 으로 폴백."""
    q = (q or '').strip()
    if not q:
        return None
    if len(q) == 6 and q.isascii() and q.isalnum():
        name = stock_name(q)
        return {'code': q, 'name': name} if name else None
    hit = _pick(stock_items(), q)
    if hit:
        return hit
    stock_name('')                       # 폴백: _name_map(코드→회사명)
    return _pick([(c, n) for c, n in _name_map.items()], q)


_exchange_traded_cache = {'date': None, 'codes': set()}
_exchange_traded_lock = threading.Lock()


def exchange_traded_codes(token):
    """공식 ETF/ETN 시장 목록을 일별 캐시. 이름으로 상품 종류를 추측하지 않는다."""
    today = now_kst().strftime('%Y-%m-%d')
    with _exchange_traded_lock:
        if _exchange_traded_cache['date'] == today:
            return _exchange_traded_cache['codes']
        codes = set()
        for market in ('8', '60', '70', '90'):
            cont, cursor, seen = 'N', '', set()
            while True:
                response = requests.post('https://api.kiwoom.com/api/dostk/stkinfo',
                    headers={'Content-Type': 'application/json;charset=UTF-8',
                             'authorization': f'Bearer {token}', 'api-id': 'ka10099',
                             'cont-yn': cont, 'next-key': cursor},
                    json={'mrkt_tp': market}, timeout=20)
                response.raise_for_status()
                body = response.json()
                if body.get('return_code') not in (None, 0):
                    raise RuntimeError('ETF/ETN 목록 조회 실패: ' + str(body.get('return_msg')))
                codes.update(str(row.get('code') or '').split('_')[0] for row in body.get('list') or [])
                cursor = response.headers.get('next-key', '')
                if response.headers.get('cont-yn', 'N').upper() != 'Y':
                    break
                if not cursor or cursor in seen:
                    raise RuntimeError('ETF/ETN 목록 연속조회 키 오류')
                seen.add(cursor); cont = 'Y'
        _exchange_traded_cache.update(date=today, codes=codes)
        return codes


_amount_previous_cache = {}
_amount_previous_lock = threading.Lock()


def build_amount_previous(code):
    """통합 일봉의 최근 거래일 직전 거래대금. 일봉/순위 모두 백만원 단위."""
    if len(code) != 6 or not code.isascii() or not code.isalnum():
        raise ValueError('잘못된 종목코드')
    today = now_kst().strftime('%Y%m%d')
    with _amount_previous_lock:
        cached = _amount_previous_cache.get(code)
        if cached and cached['day'] == today and time.time() - cached['ts'] < cached['ttl']:
            return {'amount_eok': cached['amount']}
        rows, _, _, _ = fetch_candles(cached_token(), code, 'D')
        dated = {str(row.get('dt') or ''): row for row in rows if row.get('dt')}
        dates = sorted(dated, reverse=True)
        previous = dated[dates[1]] if len(dates) > 1 else {}
        raw = previous.get('trde_prica')
        amount = abs(to_number(raw)) / 100 if raw not in (None, '') else None
        # 장 시작 전 받은 일봉은 오늘 봉이 생긴 뒤 다시 확인한다.
        ttl = 86400 if dates and dates[0] == today else 60
        _amount_previous_cache[code] = {'day': today, 'ts': time.time(), 'ttl': ttl, 'amount': amount}
        return {'amount_eok': amount}


def build_amount_rank(cont_yn='N', next_key='', exclude_etf_etn=False):
    """ka10032: 전체 시장/통합 거래소 거래대금 순위, 한 페이지."""
    def run(token):
        excluded = exchange_traded_codes(token) if exclude_etf_etn else set()
        nxt_codes = nxt_tradable_codes()
        response = requests.post(
            'https://api.kiwoom.com/api/dostk/rkinfo',
            headers={'Content-Type': 'application/json;charset=UTF-8',
                     'authorization': f'Bearer {token}', 'api-id': 'ka10032',
                     'cont-yn': cont_yn, 'next-key': next_key},
            json={'mrkt_tp': '000', 'mang_stk_incls': '0', 'stex_tp': '3'}, timeout=15)
        response.raise_for_status()
        body = response.json()
        if body.get('return_code') not in (None, 0):
            raise RuntimeError(f"거래대금 순위 API 오류: {body.get('return_msg')}")
        items = []
        for row in body.get('trde_prica_upper') or []:
            code = str(row.get('stk_cd') or '').split('_')[0]
            if not code or code in excluded:
                continue
            items.append({'code': code, 'name': row.get('stk_nm') or '',
                          'nxt': code in nxt_codes,
                          'rank': int(to_number(row.get('now_rank'))),
                          'price': abs(to_number(row.get('cur_prc'))),
                          'flu': to_number(row.get('flu_rt')),
                          'amount_eok': abs(to_number(row.get('trde_prica'))) / 100})
        return {'items': items, 'cont': response.headers.get('cont-yn', 'N').upper(),
                'next': response.headers.get('next-key', '')}
    try:
        return run(cached_token())
    except Exception:
        _token_cache['token'] = None
        return run(cached_token())


def build_amount_surge_message():
    """ETF/ETN 제외 상위 20위 중 상승·대금 전일비 30% 이상인 종목."""
    items, codes, cursors = [], set(), set()
    cont, cursor = 'N', ''
    while len(items) < 20:
        page = build_amount_rank(cont, cursor, exclude_etf_etn=True)
        for item in sorted(page['items'], key=lambda row: row['rank']):
            if item['code'] not in codes:
                codes.add(item['code'])
                items.append(item)
        if len(items) >= 20 or page['cont'] != 'Y':
            break
        cursor = page['next']
        if not cursor or cursor in cursors:
            raise RuntimeError('거래대금 순위 연속조회 키 오류')
        cursors.add(cursor)
        cont = 'Y'

    lines = ['🟢 거래대금 20위내 대금 급증종목', '',
             '순위 | 종목명 | 등락률 | 대금 | 대금 전일비', '']
    for rank, item in enumerate(items[:20], 1):
        if item['flu'] <= 0:
            continue
        previous = build_amount_previous(item['code'])['amount_eok']
        if previous is None or previous <= 0:
            continue
        amount = Decimal(str(item['amount_eok']))
        change = (amount / Decimal(str(previous)) - 1) * 100
        if change >= 30:
            percent = change.quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            display_amount = (amount / 10000).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            lines.append(f"{rank}위 | {item['name']} | {item['flu']:+.1f}% | {display_amount:,.2f}조 | {percent:+.0f}%")
    if len(lines) == 4:
        lines.append('해당 종목 없음')
    lines.extend(['', '* 등락률 0% 초과', '* 전일 대금 대비 30% 이상 증가',
                  '* 오후 4시 발송, ETF/ETN제외'])
    return '\n'.join(lines)


_amount_surge_sent_day = None


def maybe_send_amount_surge(now):
    """매 거래일 16시 전송. 실패/16시대 재시작 시 재시도하고 성공일을 보존."""
    global _amount_surge_sent_day
    now = now.astimezone(KST)
    if now.hour != 16 or now.weekday() >= 5 or is_market_holiday(now):
        return
    today = now.strftime('%Y-%m-%d')
    sent_path = os.path.join(DATA_DIR, '.amount_surge_sent')
    if _amount_surge_sent_day == today:
        return
    try:
        with open(sent_path, encoding='utf-8') as f:
            if f.read().strip() == today:
                _amount_surge_sent_day = today
                return
    except FileNotFoundError:
        pass
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    # 조회 오류는 호출자에게 전파: 일부 종목만으로 잘못된 알림을 보내지 않는다.
    if not send_telegram_message(build_amount_surge_message()):
        return
    _amount_surge_sent_day = today
    with open(sent_path + '.tmp', 'w', encoding='utf-8') as f:
        f.write(today)
    os.replace(sent_path + '.tmp', sent_path)
    print(f'  → 거래대금 급증종목 알림 전송({today} 16시)')


def amount_surge_scheduler():
    # 다른 API 수집의 지연/실패와 무관하게 분 경계마다 확인한다.
    while True:
        try:
            maybe_send_amount_surge(now_kst())
        except Exception as e:
            print(f'[거래대금 급증종목 알림 실패] {e}')
        sleep_to_next_boundary(60)


INVESTOR_CLOSE_FIELDS = (
    ('ind_netprps', '개인'), ('frgnr_netprps', '외국인'),
    ('orgn_netprps', '기관'), ('sc_netprps', '금융투자'),
    ('invtrt_netprps', '투신'), ('endw_netprps', '연기금'),
    ('etc_corp_netprps', '기타법인'), ('insrnc_netprps', '보험'),
    ('jnsinkm_netprps', '기타금융'), ('bank_netprps', '은행'),
    ('samo_fund_netprps', '사모펀드'),
)


def build_investor_close_message(now, market_key='kospi'):
    """당일 해당 시장(코스피/코스닥) 순매수를 새로 조회해 16시 알림을 구성한다."""
    now = now.astimezone(KST)
    market = MARKET_BY_KEY[market_key]
    disp = market['disp']
    token = cached_token()
    if not token:
        raise RuntimeError(f'{disp} 투자자별 매매동향 인증 실패')
    row = fetch_row(token, now.strftime('%Y%m%d'),
                    mrkt_tp=market['mrkt_tp'], inds_cd=market['inds_cd'])
    # fetch_row의 첫 업종 폴백을 종합지수 자료로 잘못 발송하지 않는다.
    if row.get('inds_cd') != market['inds_cd']:
        raise RuntimeError(f'{disp} 종합 투자자별 매매동향이 없습니다.')
    rows = []
    for key, label in INVESTOR_CLOSE_FIELDS:
        raw = row.get(key)
        if raw is None or not str(raw).strip():
            raise RuntimeError(f'{disp} {label} 순매수 데이터가 없습니다.')
        # 누락/비정상 응답을 0억으로 표시하지 않는다.
        normalized = str(raw).strip().replace(',', '').replace('+', '')
        if not re.fullmatch(r'-*\d+(?:\.\d+)?', normalized):
            raise RuntimeError(f'{disp} {label} 순매수 데이터가 올바르지 않습니다.')
        value = Decimal(str(to_number(raw))).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        if value == 0:
            value = Decimal('0')
        rows.append((label, f'{value:+,.0f}'))
    # 고정폭 글꼴의 한글(CJK) 폭은 플랫폼마다 다르다(PC는 ASCII 2칸, 모바일은 그 외).
    # 한글을 '정렬 기준 칸'에 두면 어떤 채움 문자를 써도 한쪽 플랫폼이 어긋난다.
    # 그래서 정렬이 필요한 숫자 칸을 순수 ASCII로 왼쪽에 두어 우측 정렬하고,
    # 정렬이 필요 없는 한글 라벨은 '|' 뒤 오른쪽에 둔다. '억'과 ' | '는 매 행 동일해
    # 폭이 어떻든 모든 행에서 '|'가 같은 위치에 와 어느 클라이언트에서든 정렬된다.
    amount_width = max(6, max(len(amount) for _, amount in rows))
    # 헤더의 '순매수'(6칸)는 숫자 칸 위에 근사 우측 정렬(PC 기준), 데이터는 항상 정확 정렬.
    lines = [' ' * max(0, amount_width - 4) + '순매수 | 투자주체']
    for label, amount in rows:
        if label == '보험':
            lines.append('')
        lines.append(amount.rjust(amount_width) + '억 | ' + label)
    # 첫 줄 아래에 당일 지수와 전일대비 등락률을 함께 표시한다(장 마감 후 새로 조회).
    irow = fetch_index(token, market['idx_cd'])
    index_value = abs(to_number(irow.get('cur_prc')))
    if index_value == 0:
        raise RuntimeError(f'{disp} 지수 데이터가 없습니다.')
    change_rate = to_number(irow.get('flu_rt'))
    index_line = f"* 지수 : {index_value:,.2f}p ({change_rate:+.2f}%)"
    trade_value = format_trade_value(abs(to_number(irow.get('trde_prica'))))   # 단위: 백만원
    if trade_value:
        index_line += f"\n* 대금 : {trade_value}"
    title = f"🟢 {disp} 투자자별 매매동향({now:%Y-%m-%d, %H:%M})"
    return title + '\n\n' + index_line + '\n\n<pre>' + escape('\n'.join(lines)) + '</pre>'


def format_trade_value(million_won):
    """백만원 단위 거래대금 → 조 단위 소수점 두 자리('12.35조'). 0이면 ''."""
    if million_won <= 0:
        return ''
    jo = (Decimal(str(million_won)) / Decimal(1000000)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return f'{jo:,.2f}조'


_investor_close_sent_day = None


def maybe_send_investor_close(now):
    """매 거래일 16시 발송; 16시대 실패 재시도 및 재시작 중복 방지."""
    global _investor_close_sent_day
    now = now.astimezone(KST)
    if now.hour != 16 or now.weekday() >= 5 or is_market_holiday(now):
        return
    today = now.strftime('%Y-%m-%d')
    if _investor_close_sent_day == today:
        return
    sent_path = os.path.join(DATA_DIR, '.kospi_investor_close_sent')
    try:
        with open(sent_path, encoding='utf-8') as f:
            if f.read().strip() == today:
                _investor_close_sent_day = today
                return
    except FileNotFoundError:
        pass
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    # 코스피·코스닥 메시지를 모두 만든 뒤(둘 중 하나라도 데이터가 없으면 예외 → 재시도로
    # 부분 발송 방지) 코스피 먼저, 코스닥 다음 순으로 보낸다. 둘 다 성공해야 완료 기록.
    messages = [build_investor_close_message(now, key) for key in ('kospi', 'kosdaq')]
    for message in messages:
        if not send_telegram_message(message, parse_mode='HTML'):
            return
    _investor_close_sent_day = today
    with open(sent_path + '.tmp', 'w', encoding='utf-8') as f:
        f.write(today)
    os.replace(sent_path + '.tmp', sent_path)
    print(f'  → 투자자별 매매동향(코스피·코스닥) 전송({today} 16시)')


# ── 국내 ETF 등락률 상위(ka40004 ETF전체시세) 텔레그램: 거래일 09:10, 09:20, 10:00 ──
ETF_TOP_SLOTS = ((9, 10), (9, 20), (10, 0))   # 슬롯 시작부터 30분(다음 슬롯 전까지) 재시도
ETF_TOP_SIZE = 10
ETF_TOP_MAX_PAGES = 20
# 키움 API에 레버리지 제외 옵션이 없어 배수(drng)와 종목명으로 거른다(단일종목 레버리지 포함 전부 제외).
_LEVERAGE_NAME = re.compile(r'레버리지|울트라|(?<![\d.])(?:[2-9]|1\.\d+)\s*[X배]', re.I)


def is_leveraged_etf(item):
    if _LEVERAGE_NAME.search(item.get('stk_nm') or ''):
        return True
    try:
        multiple = abs(float(str(item.get('drng') or '').replace(',', '')))
    except ValueError:
        return False
    return 1 < multiple <= 10


# ETF 해외 제외 필터(웹 'ETF 전체 등락률'·텔레그램 공통): 종목명에 아래 키워드가 있으면 해외 ETF로 본다.
_OVERSEAS_ETF_NAME = re.compile(r'미국|글로벌|차이나')


def is_overseas_etf(name):
    return bool(_OVERSEAS_ETF_NAME.search(name or ''))


def fetch_etf_change_top(token, size=ETF_TOP_SIZE, max_pages=ETF_TOP_MAX_PAGES):
    """ka40004로 국내 ETF 전체 시세를 받아 레버리지·해외 제외 후 등락률 상위 size개."""
    body = {'txon_type': '0', 'navpre': '0', 'mngmcomp': '0000', 'txon_yn': '0',
            'trace_idex': '0', 'stex_tp': '1'}
    rows, cont_yn, next_key = [], 'N', ''
    for page in range(max_pages):
        if page:
            time.sleep(0.2)
        headers = {'Content-Type': 'application/json;charset=UTF-8',
                   'authorization': f'Bearer {token}', 'cont-yn': cont_yn,
                   'next-key': next_key, 'api-id': 'ka40004'}
        resp = requests.post('https://api.kiwoom.com/api/dostk/etf', headers=headers,
                             json=body, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get('return_code') not in (None, 0):
            raise RuntimeError(f"ETF전체시세 API 오류: {data.get('return_msg')}")
        rows += data.get('etfall_mrpr') or []
        cont_yn, next_key = resp.headers.get('cont-yn', 'N'), resp.headers.get('next-key', '')
        if cont_yn != 'Y' or not next_key:
            break
    picked = [x for x in rows if x.get('stk_cd') and not is_leveraged_etf(x)
              and not is_overseas_etf(x.get('stk_nm'))]
    if not picked:
        raise RuntimeError('국내 ETF 시세 데이터가 비어 있습니다.')
    picked.sort(key=lambda x: to_number(x.get('pre_rt')), reverse=True)
    return picked[:size]


def build_etf_top_message(now, items):
    lines = [f"🟢 🇰🇷 국내 ETF 등락률 상위 ({now:%Y-%m-%d, %H:%M})", '']
    for i, x in enumerate(items, 1):
        rate = to_number(x.get('pre_rt'))
        lines.append(f"{i:>2}위 | {x.get('stk_nm')}({x.get('stk_cd')}) | {rate:+.2f}%")
    lines += ['', '기준: 전일 대비 상승률 · 레버리지(단일종목 포함)·해외 제외']
    return '\n'.join(lines)


_etf_top_sent = set()


def maybe_send_etf_top(now):
    """거래일 09:10·09:20·10:00 발송; 슬롯 30분(다음 슬롯 전까지) 실패 재시도, 재시작 중복 방지."""
    now = now.astimezone(KST)
    if now.weekday() >= 5 or is_market_holiday(now):
        return
    minutes = now.hour * 60 + now.minute
    # 이미 시작한 슬롯 중 가장 늦은 것(다음 슬롯이 시작되면 이전 슬롯 재시도는 끝난다).
    started = [(h, m) for h, m in ETF_TOP_SLOTS if 0 <= minutes - (h * 60 + m) < 30]
    slot = f'{started[-1][0]:02d}:{started[-1][1]:02d}' if started else None
    if slot is None:
        return
    key = f"{now:%Y-%m-%d} {slot}"
    if key in _etf_top_sent:
        return
    sent_path = os.path.join(DATA_DIR, '.etf_top_sent')
    try:
        with open(sent_path, encoding='utf-8') as f:
            _etf_top_sent.update(f.read().split('\n'))
    except FileNotFoundError:
        pass
    if key in _etf_top_sent or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    token = cached_token()
    if not token:
        raise RuntimeError('인증 실패')
    message = build_etf_top_message(now, fetch_etf_change_top(token))
    if not send_telegram_message(message):
        return
    _etf_top_sent.add(key)
    today = [k for k in _etf_top_sent if k.startswith(f"{now:%Y-%m-%d}")]
    with open(sent_path + '.tmp', 'w', encoding='utf-8') as f:
        f.write('\n'.join(sorted(today)))
    os.replace(sent_path + '.tmp', sent_path)
    print(f'  → 국내 ETF 등락률 상위 전송({key})')


# ── 오전 10시 거래대금 텔레그램: 코스피·코스닥 지수 거래대금 + 거래대금 상위 종목 ──
AMOUNT_MORNING_SLOT = (10, 0)       # 거래일 10:00, 실패 시 10:29까지 재시도
AMOUNT_MORNING_SIZE = 10


def format_jo(eok):
    """억 단위 금액 → 조 단위 소수점 두 자리('8.12조', '0.10조')."""
    jo = (Decimal(str(eok)) / 10000).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return f'{jo:,.2f}조'


def build_amount_morning_message(now, size=AMOUNT_MORNING_SIZE):
    token = cached_token()
    if not token:
        raise RuntimeError('인증 실패')
    lines = [f"🟢 거래대금 ({now:%Y-%m-%d, %H:%M})", '']
    for key in ('kospi', 'kosdaq'):
        market = MARKET_BY_KEY[key]
        million = abs(to_number(fetch_index(token, market['idx_cd']).get('trde_prica')))   # 백만원
        if not million:
            raise RuntimeError(f"{market['disp']} 거래대금 데이터가 없습니다.")
        lines.append(f"* {market['disp']} : {format_jo(million / 100)}")
    # ETF/ETN 제외 상위 종목(필요하면 다음 페이지까지). 16시 대금 급증 메시지와 같은 방식·형식.
    items, codes, cont, cursor, seen = [], set(), 'N', '', set()
    while len(items) < size:
        page = build_amount_rank(cont, cursor, exclude_etf_etn=True)
        for item in sorted(page['items'], key=lambda row: row['rank']):
            if item['code'] not in codes:
                codes.add(item['code'])
                items.append(item)
        if page['cont'] != 'Y' or not page['next'] or page['next'] in seen:
            break
        seen.add(page['next']); cont, cursor = 'Y', page['next']
    if not items:
        raise RuntimeError('거래대금 상위 데이터가 없습니다.')
    lines += ['', '순위 | 종목명 | 등락률 | 대금', '']
    for i, x in enumerate(items[:size], 1):
        lines.append(f"{i}위 | {x['name']} | {to_number(x.get('flu')):+.1f}% | {format_jo(x['amount_eok'])}")
    lines += ['', f'* 거래대금 상위 {size}종목', '* 오전 10시 발송, ETF/ETN제외']
    return '\n'.join(lines)


_amount_morning_sent_day = None


def maybe_send_amount_morning(now):
    """거래일 10:00 발송; 10:29까지 실패 재시도, 재시작 중복 방지."""
    global _amount_morning_sent_day
    now = now.astimezone(KST)
    if now.weekday() >= 5 or is_market_holiday(now):
        return
    h, m = AMOUNT_MORNING_SLOT
    if not 0 <= now.hour * 60 + now.minute - (h * 60 + m) < 30:
        return
    today = now.strftime('%Y-%m-%d')
    if _amount_morning_sent_day == today:
        return
    sent_path = os.path.join(DATA_DIR, '.amount_morning_sent')
    try:
        with open(sent_path, encoding='utf-8') as f:
            if f.read().strip() == today:
                _amount_morning_sent_day = today
                return
    except FileNotFoundError:
        pass
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    if not send_telegram_message(build_amount_morning_message(now)):
        return
    _amount_morning_sent_day = today
    with open(sent_path + '.tmp', 'w', encoding='utf-8') as f:
        f.write(today)
    os.replace(sent_path + '.tmp', sent_path)
    print(f'  → 오전 거래대금 전송({today} 10시)')


def investor_close_scheduler():
    # 거래대금 급증 알림의 다수 종목 조회가 이 알림을 지연시키지 않도록 분리.
    while True:
        try:
            maybe_send_investor_close(now_kst())
        except Exception as e:
            print(f'[코스피 투자자별 매매동향 알림 실패] {e}')
        try:
            maybe_send_etf_top(now_kst())
        except Exception as e:
            print(f'[국내 ETF 등락률 상위 알림 실패] {e}')
        try:
            maybe_send_amount_morning(now_kst())
        except Exception as e:
            print(f'[오전 거래대금 알림 실패] {e}')
        sleep_to_next_boundary(60)


def build_rank():
    """조회수 상위 20종목: 순위/종목명/코드/등락율/부호."""
    def run(tok):
        rows = fetch_rank(tok)
        nxt_codes = nxt_tradable_codes()
        out = []
        for i, r in enumerate(rows[:20]):
            out.append({
                'rank': i + 1,
                'nxt': str(r.get('stk_cd') or '').split('_')[0] in nxt_codes,
                'name': r.get('stk_nm', ''),
                'code': r.get('stk_cd', ''),
                'rank_sign': str(r.get('rank_chg_sign') or '').strip(),   # +:상승 -:하락
                'rank_chg': str(r.get('rank_chg') or '').strip(),
                'price': abs(to_number(r.get('past_curr_prc'))),           # 기준시점 주가(절댓값)
                'psign': str(r.get('base_comp_sign') or ''),              # 1상한2상승3보합4하한5하락
                'chgr': to_number(r.get('base_comp_chgr')),               # 기준시점 등락율(%)
                'prev': to_number(r.get('prev_base_chgr')),               # 직전(30초 전) 대비율(%)
            })
        return out
    try:
        items = run(cached_token())
    except Exception:
        _token_cache['token'] = None
        items = run(cached_token())
    return {'items': items}


WIDGET_RANK_KEY = 'widget:rank'
WIDGET_RANK_TTL = 30          # 키움 호출은 30초에 한 번. 외부 요청은 캐시만 읽는다.


def build_widget_rank():
    """외부 위젯용 실시간 조회순위. 빈 결과는 실패로 보아 직전 순위를 유지시킨다."""
    items = build_rank()['items']
    if not items:
        raise RuntimeError('조회순위 결과가 비어 있습니다.')
    return {'items': [{'rank': x['rank'], 'name': x['name'],
                       'code': str(x['code']).split('_')[0],
                       'price': x['price'], 'change_rate': x['chgr'],
                       'nxt': bool(x.get('nxt'))} for x in items]}


def widget_rank_payload():
    """항상 200으로 줄 본문. 키움 실패·장 마감 후에도 마지막 순위(디스크 보존)를 준다."""
    try:
        data = PUBLIC_CACHE.get(WIDGET_RANK_KEY, build_widget_rank, WIDGET_RANK_TTL, wait=False)
    except Exception:
        data = None
    if not data:
        return {'updated_at': None, 'stale': True, 'items': []}
    cache = data.pop('_cache', {})
    updated = cache.get('updated_at')
    if updated:
        updated = datetime.fromisoformat(updated).astimezone(KST).isoformat(timespec='seconds')
    items = data.get('items', [])
    # 장 마감 후엔 예전 형식(nxt 없음)으로 저장된 마지막 순위를 줄 수 있어, 백그라운드에서 이미
    # 읽어 둔 종목목록의 NXT 정보로 채운다(요청 처리 중 키움 호출 없음).
    nxt_codes = _stock_items.get('nxt_codes') or set()
    for item in items:
        if 'nxt' not in item:
            item['nxt'] = str(item.get('code', '')).split('_')[0] in nxt_codes
    return {'updated_at': updated, 'stale': bool(cache.get('stale')), 'items': items}


# 프로그램 순매수 상위 종목(ka90003) — 시장구분 코드
_PRM_MRKT = {'kospi': 'P00101', 'kosdaq': 'P10102'}


def fetch_prm_upper(token, mrkt_tp, trde_upper_tp='2', amt_qty_tp='1', stex_tp='3'):
    """ka90003(프로그램순매수상위50). trde_upper_tp 2:순매수상위, stex_tp 3:통합."""
    url = 'https://api.kiwoom.com/api/dostk/stkinfo'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': 'N', 'next-key': '', 'api-id': 'ka90003',
    }
    data = {'trde_upper_tp': trde_upper_tp, 'amt_qty_tp': amt_qty_tp,
            'mrkt_tp': mrkt_tp, 'stex_tp': stex_tp}
    resp = requests.post(url, headers=headers, json=data, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') not in (None, 0):
        raise RuntimeError(f"프로그램순매수상위 API 오류: {body.get('return_msg')}")
    return body.get('prm_netprps_upper_50') or []


def build_prm_upper(market_key, side='2'):
    """프로그램 상위: 순위/종목명/코드/현재가/등락률/프로그램순매수금액(백만원).
    side '2':순매수상위, '1':순매도상위(ka90003 trde_upper_tp).
    market_key='all'이면 코스피+코스닥을 합쳐 재정렬(순매수는 내림차순, 순매도는 오름차순)."""
    side = '1' if str(side) == '1' else '2'
    if market_key == 'all':
        items = []
        for mk in ('kospi', 'kosdaq'):
            items += build_prm_upper(mk, side).get('items', [])
        # 순매수(2): 큰 순매수금액 먼저 / 순매도(1): 큰 순매도금액(가장 음수) 먼저
        items.sort(key=lambda x: (x.get('net') or 0), reverse=(side == '2'))
        for i, it in enumerate(items):
            it['rank'] = i + 1
        return {'market': 'all', 'side': side, 'items': items}
    mrkt_tp = _PRM_MRKT.get(market_key, 'P00101')

    def run(tok):
        out = []
        for r in fetch_prm_upper(tok, mrkt_tp, trde_upper_tp=side):
            out.append({
                'rank': to_number(r.get('rank')),
                'code': (r.get('stk_cd') or '').split('_')[0],
                'name': r.get('stk_nm', ''),
                'cur': abs(to_number(r.get('cur_prc'))),
                'flu': to_number(r.get('flu_rt')),
                'sig': str(r.get('flu_sig') or ''),
                'net': to_number(r.get('prm_netprps_amt')),   # 백만원
            })
        return out

    try:
        items = run(cached_token())
    except Exception:
        _token_cache['token'] = None
        items = run(cached_token())
    return {'market': market_key, 'side': side, 'items': items}


# ── 종목 캔들 차트 (분/일/주/월봉) ──
# tf -> (api-id, 응답 리스트 키, 시간 필드, 추가 요청 파라미터)
_CANDLE_TF = {
    '1m':  ('ka10080', 'stk_min_pole_chart_qry', 'cntr_tm', {'tic_scope': '1'}),
    '3m':  ('ka10080', 'stk_min_pole_chart_qry', 'cntr_tm', {'tic_scope': '3'}),
    '5m':  ('ka10080', 'stk_min_pole_chart_qry', 'cntr_tm', {'tic_scope': '5'}),
    '10m': ('ka10080', 'stk_min_pole_chart_qry', 'cntr_tm', {'tic_scope': '10'}),
    '15m': ('ka10080', 'stk_min_pole_chart_qry', 'cntr_tm', {'tic_scope': '15'}),
    'D':   ('ka10081', 'stk_dt_pole_chart_qry',  'dt', {}),
    'W':   ('ka10082', 'stk_stk_pole_chart_qry', 'dt', {}),
    'M':   ('ka10083', 'stk_mth_pole_chart_qry', 'dt', {}),
}


def fetch_candles(token, code, tf, cont_yn='N', next_key=''):
    """분/일/주/월봉 1페이지 조회. (행 리스트, 시간필드명, 응답 cont-yn, next-key) 반환."""
    api_id, list_key, tkey, extra = _CANDLE_TF[tf]
    is_index = code.startswith('index:')
    if is_index:
        if code not in ('index:kospi', 'index:kosdaq'):
            raise ValueError('지원하지 않는 지수')
        api_id, list_key = ('ka20005', 'inds_min_pole_qry') if tf.endswith('m') else {
            'D': ('ka20006', 'inds_dt_pole_qry'), 'W': ('ka20007', 'inds_stk_pole_qry'),
            'M': ('ka20008', 'inds_mth_pole_qry')}[tf]
    url = 'https://api.kiwoom.com/api/dostk/chart'
    headers = {
        'Content-Type': 'application/json;charset=UTF-8',
        'authorization': f'Bearer {token}',
        'cont-yn': cont_yn, 'next-key': next_key, 'api-id': api_id,
    }
    # 거래소 접미사 없는 6자리는 통합(SOR/_AL, NXT+KRX 최우선)으로 조회
    stk_cd = code if '_' in code else f'{code}_AL'
    data = {'stk_cd': stk_cd, 'base_dt': now_kst().strftime('%Y%m%d'), 'upd_stkpc_tp': '1'}
    if is_index:
        data = {'inds_cd': '001' if code == 'index:kospi' else '101', 'base_dt': now_kst().strftime('%Y%m%d')}
    data.update(extra)
    resp = requests.post(url, headers=headers, json=data, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get('return_code') not in (None, 0):
        raise RuntimeError(f"차트 API 오류: {body.get('return_msg')}")
    cy = (resp.headers.get('cont-yn', '') or '').upper()
    nk = resp.headers.get('next-key', '') or ''
    rows = body.get(list_key) or []
    if is_index:
        rows = [dict(row) for row in rows]
        for row in rows:
            for field in ('cur_prc', 'open_pric', 'high_pric', 'low_pric', 'pred_pre'):
                if row.get(field) not in (None, ''):
                    row[field] = to_number(row[field]) / 100
    return rows, tkey, cy, nk


def build_candles(code, tf, limit=240, cont_yn='N', next_key='', latest_only=False):
    """종목 캔들 차트(시간 오름차순 OHLCV).
    분봉(1/3/10/15분)은 '최신 거래일 세션'을 장시작(09:00)까지 자동 연속조회해서 보여준다.
    latest_only=True이면 첫 페이지부터 표시하고 과거 봉은 next-key로 추가 조회한다.
    조회된 분봉은 이전 거래일 데이터까지 모두 표시한다.
    일/주/월봉은 최근 limit개를 표시하고 나머지는 history로 보존한다.
    연속조회는 다음 1페이지를 필터 없이 반환한다."""
    tf = tf if tf in _CANDLE_TF else 'D'
    is_min = tf.endswith('m')

    def run(tok):
        rows_all = []
        cont, nk, pages, tkey = cont_yn, next_key, 0, None
        session_open = None
        while True:
            rows, tkey, cy, nk2 = fetch_candles(tok, code, tf, cont, nk)
            rows_all.extend(rows)
            pages += 1
            if latest_only or not is_min or cont_yn == 'Y':
                break                                   # 일/주/월은 1페이지면 충분
            if session_open is None:
                # 최신 세션 일자 = 첫 페이지의 가장 큰 날짜(오늘 or 직전 거래일)
                latest = max((str(r.get(tkey) or '')[:8] for r in rows), default='')
                session_open = (latest + '090000') if latest else ''
            oldest = min((str(r.get(tkey) or '') for r in rows), default='')
            # 세션 장시작까지 내려갔거나 · 다음 페이지 없거나 · 상한(20p) 도달 시 종료
            if cy != 'Y' or not nk2 or (session_open and oldest and oldest <= session_open) or pages >= 20:
                break
            cont, nk = 'Y', nk2
        out = []
        for r in rows_all:
            previous_close = None
            if r.get('pred_pre') not in (None, ''):
                change = to_number(r['pred_pre'])
                sign = str(r.get('pred_pre_sig') or '')
                if sign in ('4', '5'):
                    change = -abs(change)
                elif sign in ('1', '2'):
                    change = abs(change)
                previous_close = abs(to_number(r.get('cur_prc'))) - change
                if previous_close <= 0:
                    previous_close = None
            out.append({
                't': str(r.get(tkey) or ''),
                'o': abs(to_number(r.get('open_pric'))),
                'h': abs(to_number(r.get('high_pric'))),
                'l': abs(to_number(r.get('low_pric'))),
                'c': abs(to_number(r.get('cur_prc'))),
                'previous_close': previous_close,
                'v': abs(to_number(r.get('trde_qty'))),
                # 일봉은 백만원, 주/월봉은 원 단위. 분봉은 종가×거래량으로 추정.
                'amount_eok': (abs(to_number(r.get('cur_prc'))) * abs(to_number(r.get('trde_qty'))) / 100_000_000
                               if is_min and not code.startswith('index:') and r.get('cur_prc') not in (None, '') and r.get('trde_qty') not in (None, '')
                               else (abs(to_number(r['trde_prica'])) / (100 if tf == 'D' else 100_000_000)
                                     if not is_min and r.get('trde_prica') not in (None, '') else None)),
            })
        return out, session_open, cy, nk2

    try:
        items, session_open, cy, nk = run(cached_token())
    except Exception:
        _token_cache['token'] = None
        items, session_open, cy, nk = run(cached_token())
    items = [it for it in items if it['t'] and it['h'] > 0]
    items.sort(key=lambda x: x['t'])
    if code.startswith('index:') and tf == 'D':
        for i, item in enumerate(items):
            if item['previous_close'] is None and i:
                item['previous_close'] = items[i - 1]['c']
    all_items = items
    if cont_yn == 'Y':
        pass
    elif not is_min and limit and len(items) > limit:
        items = items[-limit:]
    shown = {it['t'] for it in items}
    history = [it for it in all_items if it['t'] not in shown]
    return {'code': code, 'tf': tf, 'items': items, 'history': history, 'cont': cy, 'next': nk}


_credit_ratio_cache = {}


def build_credit_ratio(code):
    if len(code) != 6 or not code.isascii() or not code.isalnum():
        raise ValueError('종목코드는 6자리 영문·숫자여야 합니다.')
    today = now_kst().strftime('%Y%m%d')
    cached = _credit_ratio_cache.get((code, today))
    if cached and time.time() - cached['ts'] < 60:
        return cached['data']
    def request(token):
        response = requests.post('https://api.kiwoom.com/api/dostk/stkinfo', headers={
            'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {token}',
            'api-id':'ka10013', 'cont-yn':'N', 'next-key':''},
            json={'stk_cd':code, 'dt':today, 'qry_tp':'1'}, timeout=15)
        response.raise_for_status()
        body = response.json()
        if body.get('return_code') not in (None, 0):
            raise RuntimeError(body.get('return_msg') or '신용잔고율 조회 실패')
        return body.get('crd_trde_trend') or []
    try:
        rows = request(cached_token())
    except Exception:
        _token_cache['token'] = None
        rows = request(cached_token())
    valid = [row for row in rows if row.get('remn_rt') not in (None, '')
             and len(str(row.get('dt', ''))) == 8 and str(row['dt']) <= today]
    latest = max(valid, key=lambda row: str(row['dt']), default=None)
    data = {'code':code, 'date':str(latest['dt']) if latest else '',
            'ratio':to_number(latest['remn_rt']) if latest else None, 'today':today}
    _credit_ratio_cache[(code, today)] = {'ts':time.time(), 'data':data}
    return data


def build_stock_investors(code, cont='N', next_key='', mode='1'):
    if len(code) != 6 or not code.isascii() or not code.isalnum():
        raise ValueError('종목코드는 6자리 영문·숫자여야 합니다.')
    mode = mode if mode in ('1', '2') else '1'
    def request(token):
        response = requests.post('https://api.kiwoom.com/api/dostk/stkinfo', headers={
            'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {token}',
            'api-id':'ka10059', 'cont-yn':cont, 'next-key':next_key},
            json={'stk_cd':code + '_AL', 'dt':now_kst().strftime('%Y%m%d'), 'amt_qty_tp':mode,
                  'trde_tp':'0', 'unit_tp':'1'}, timeout=15)
        response.raise_for_status()
        body = response.json()
        if body.get('return_code') not in (None, 0):
            raise RuntimeError(body.get('return_msg') or '투자자 수급 조회 실패')
        fields = ['ind_invsr','frgnr_invsr','orgn','fnnc_invt','invtrt','penfnd_etc','samo_fund','etc_corp']
        items = [{'date':str(row.get('dt', '')), **{field:to_number(row[field]) / (100 if mode == '1' else 1)
                 if row.get(field) not in (None, '') else None for field in fields}}
                 for row in body.get('stk_invsr_orgn', [])]
        return {'code':code, 'items':sorted(items,key=lambda item:item['date'],reverse=True),
                'cont':response.headers.get('cont-yn','N'), 'next':response.headers.get('next-key',''), 'unit':'억' if mode == '1' else '주'}
    try:
        return request(cached_token())
    except Exception:
        _token_cache['token'] = None
        return request(cached_token())


def build_stock_memo(code):
    if len(code) != 6 or not code.isascii() or not code.isalnum():
        raise ValueError('종목코드는 6자리 영문·숫자여야 합니다.')
    def request(token):
        response = requests.post('https://api.kiwoom.com/api/dostk/stkinfo', headers={
            'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {token}',
            'api-id':'ka10103', 'cont-yn':'N', 'next-key':''},
            json={'input_list':[{'stk_cd':code}]}, timeout=15)
        response.raise_for_status()
        body = response.json()
        if body.get('return_code') not in (None, 0):
            raise RuntimeError(body.get('return_msg') or '메모 조회 실패')
        row = next((row for row in body.get('result_list', []) if row.get('stk_cd') == code), {})
        return {'code':code, 'memo':str(row.get('memo') or '')}
    try:
        return request(cached_token())
    except Exception:
        _token_cache['token'] = None
        return request(cached_token())


_etf_quotes_cache = {'ts':0, 'data':None}
_etf_quotes_lock = threading.Lock()


def is_single_stock_leverage(name, tracking_name, stock_names):
    if not re.search(r'레버리지|2X|2배', name, re.I):
        return False
    if '단일종목' in name.replace(' ', ''):
        return True
    # 종목명/추적지수에서 운용사와 레버리지 표기를 제거한 뒤 기초종목명과 비교한다.
    def normalize(text):
        text = re.sub(r'^(KODEX|TIGER|KIWOOM|KOSEF|KINDEX|ACE|RISE|KBSTAR|SOL|PLUS|ARIRANG|HANARO|TIMEFOLIO|WON|BNK|1Q|FOCUS|TRUSTON|UNICORN|KOACT)\s*', '', text.upper())
        text = re.sub(r'\([^)]*\)', '', text)
        text = re.sub(r'레버리지|2X|2배|DAILY|일간|합성|액티브|환헤지', '', text)
        text = re.sub(r'^(미국|한국)', '', text.strip())
        return re.sub(r'[^0-9A-Z가-힣]', '', text)
    known = stock_names
    known.update({'삼성전자','SK하이닉스','테슬라','TESLA','엔비디아','NVIDIA','애플','APPLE','아마존','AMAZON',
                  '마이크로소프트','MICROSOFT','구글','알파벳','ALPHABET','메타','META','브로드컴','BROADCOM',
                  '팔란티어','PALANTIR','코인베이스','COINBASE','AMD','넷플릭스','NETFLIX'})
    return normalize(name) in known or bool(tracking_name and normalize(tracking_name) in known)


def build_etf_quotes():
    with _etf_quotes_lock:
        if _etf_quotes_cache['data'] is not None and time.time() - _etf_quotes_cache['ts'] < 60:
            return _etf_quotes_cache['data']
        def request_all(token):
            items, cont, cursor, seen = {}, 'N', '', set()
            while True:
                response = requests.post('https://api.kiwoom.com/api/dostk/etf', headers={
                    'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {token}',
                    'api-id':'ka40004', 'cont-yn':cont, 'next-key':cursor},
                    json={'txon_type':'0','navpre':'0','mngmcomp':'0000','txon_yn':'0','trace_idex':'0','stex_tp':'3'}, timeout=15)
                response.raise_for_status()
                body = response.json()
                if body.get('return_code') not in (None, 0):
                    raise RuntimeError(body.get('return_msg') or 'ETF 조회 실패')
                for row in body.get('etfall_mrpr', []):
                    code = str(row.get('stk_cd') or '').split('_')[0]
                    if not code: continue
                    items[code] = {'code':code, 'name':row.get('stk_nm',''),
                                   'tracking_name':row.get('trace_idex_nm',''),
                                   'price':abs(to_number(row.get('close_pric'))),
                                   'flu':to_number(row.get('pre_rt')), 'volume':abs(to_number(row.get('trde_qty')))}
                cont = response.headers.get('cont-yn','N').upper()
                cursor = response.headers.get('next-key','')
                if cont != 'Y': break
                if not cursor or cursor in seen or len(seen) >= 100:
                    raise RuntimeError('ETF 연속조회가 완료되지 않았습니다. 다시 조회하세요.')
                seen.add(cursor)
                time.sleep(0.5)
            stock_names = {re.sub(r'[^0-9A-Z가-힣]', '', name.upper()) for code,name in (_stock_items.get('items') or [])}
            for item in items.values():
                tracking = item.pop('tracking_name')
                item['overseas'] = is_overseas_etf(item['name'])
                item['single_stock_leverage'] = is_single_stock_leverage(item['name'], tracking, stock_names)
            return {'items':sorted(items.values(),key=lambda item:(-item['flu'],item['code']))}
        try:
            data = request_all(cached_token())
        except Exception:
            _token_cache['token'] = None
            data = request_all(cached_token())
        _etf_quotes_cache.update(ts=time.time(),data=data)
        return data


_alert_price_cache = {}
_alert_price_lock = threading.Lock()


def in_alert_price_window(now=None):
    now = now if now is not None else now_kst()
    return now.weekday() < 5 and 8 <= now.hour < 20


def build_alert_prices(codes):
    if not in_alert_price_window():
        return {'items':[], 'errors':[], 'outside_hours':True}
    codes = list(dict.fromkeys(codes))
    if len(codes) > 10 or any(len(code) != 6 or not code.isascii() or not code.isalnum() for code in codes):
        raise ValueError('최대 10개의 유효한 종목코드만 조회할 수 있습니다.')
    items, errors = [], []
    with _alert_price_lock:
        for code in codes:
            if not in_alert_price_window():
                return {'items':[], 'errors':[], 'outside_hours':True}
            cached = _alert_price_cache.get(code)
            if cached and time.time() - cached['ts'] < 5:
                items.append(cached['data']); continue
            try:
                response = requests.post('https://api.kiwoom.com/api/dostk/stkinfo', headers={
                    'Content-Type':'application/json;charset=UTF-8', 'authorization':f'Bearer {cached_token()}',
                    'api-id':'ka10001', 'cont-yn':'N', 'next-key':''},
                    json={'stk_cd':code + '_AL'}, timeout=15)
                response.raise_for_status()
                body = response.json()
                if body.get('return_code') not in (None, 0):
                    raise RuntimeError(body.get('return_msg') or '현재가 조회 실패')
                raw = str(body.get('cur_prc') or '').strip()
                price = abs(to_number(raw))
                if not raw or price <= 0:
                    raise RuntimeError('유효한 현재가가 없습니다.')
                data = {'code':code, 'price':price, 'checked_at':now_kst().strftime('%Y-%m-%d %H:%M:%S KST')}
                _alert_price_cache[code] = {'ts':time.time(), 'data':data}; items.append(data)
            except Exception as error:
                errors.append({'code':code, 'error':str(error)})
            if code != codes[-1]: time.sleep(0.5)
    return {'items':items, 'errors':errors}


_intraday_investor_cache = {}
_intraday_investor_lock = threading.Lock()


def intraday_snapshot_path(day):
    return os.path.join(DATA_DIR, f'intraday_investors_{day}.jsonl')


def read_intraday_snapshots(day):
    path = intraday_snapshot_path(day)
    if not os.path.exists(path): return []
    records = []
    with open(path, encoding='utf-8') as source:
        for line in source:
            try:
                record = json.loads(line)
                if isinstance(record,dict): records.append(record)
            except (ValueError,TypeError): continue
    return records


def record_intraday_groups(groups, side):
    now = now_kst()
    day = now.strftime('%Y-%m-%d')
    records = read_intraday_snapshots(day)
    latest = {record['orgn']:record for record in records if record.get('side')==side and record.get('orgn') in ('9000','9999')}
    times = {}
    for orgn,items in groups.items():
        previous = latest.get(orgn)
        before = {item['code']:item['net'] for item in previous.get('items',[])} if previous else None
        current = {item['code']:item['net'] for item in items}
        if items and current != before:
            record = {'side':side,'orgn':orgn,'observed_at':now.strftime('%Y-%m-%d %H:%M:%S KST'),'items':items}
            with open(intraday_snapshot_path(day),'a',encoding='utf-8') as target:
                target.write(json.dumps(record,ensure_ascii=False)+'\n')
            previous = record
        times[orgn] = previous.get('observed_at','') if previous else ''
    return times


def build_intraday_history(code, orgn, side):
    if len(code)!=6 or not code.isascii() or not code.isalnum() or orgn not in ('9000','9999') or side not in ('1','2'):
        raise ValueError('올바른 종목·투자자·매매구분이 필요합니다.')
    day = now_kst().strftime('%Y-%m-%d')
    with _intraday_investor_lock:
        records = [record for record in read_intraday_snapshots(day) if record.get('orgn') in ('9000','9999') and record.get('side')==side]
    # 두 투자자의 변경 시각을 합치고, 다른 투자자의 값은 마지막 확인값을 유지한다.
    events = {}
    for record in records:
        events.setdefault(record.get('observed_at',''), {})[record['orgn']] = record
    items, latest = [], {'9000':None, '9999':None}
    for stamp, updates in sorted(events.items()):
        values = {}
        for investor in ('9000','9999'):
            previous = latest[investor]
            if investor in updates:
                found = next((item for item in updates[investor].get('items',[]) if item.get('code')==code),None)
                latest[investor] = found.get('net') if found else None
            value = latest[investor]
            values[investor] = {'net':value, 'change':value-previous if value is not None and previous is not None else None}
        items.append({'round':len(items)+1, 'time':stamp, 'foreign':values['9000'],
                      'institution':values['9999'], **values[orgn]})
    return {'code':code,'orgn':orgn,'side':side,'date':day,'items':items}


def collect_intraday_investors():
    for side in ('1','2'):
        try: build_intraday_investors(side,'1')
        except Exception as error: print(f'[잠정 수급 수집 실패] {error}')


def build_intraday_investors(side='1', mode='2'):
    side = side if side in ('1','2') else '1'
    mode = mode if mode in ('1','2') else '2'
    key = (side,mode,now_kst().strftime('%Y-%m-%d'))
    with _intraday_investor_lock:
        cached = _intraday_investor_cache.get(key)
        if cached and time.time()-cached['ts'] < 60:
            return cached['data']
        def request_all(token):
            groups = {}
            for orgn in ('9000','9999'):
                items, cont, cursor, seen = {}, 'N', '', set()
                while True:
                    response = requests.post('https://api.kiwoom.com/api/dostk/rkinfo',headers={
                        'Content-Type':'application/json;charset=UTF-8','authorization':f'Bearer {token}',
                        'api-id':'ka10065','cont-yn':cont,'next-key':cursor},
                        json={'trde_tp':side,'mrkt_tp':'000','orgn_tp':orgn,'amt_qty_tp':mode},timeout=15)
                    response.raise_for_status()
                    body = response.json()
                    if body.get('return_code') not in (None,0):
                        raise RuntimeError(body.get('return_msg') or '장중 투자자별 매매상위 조회 실패')
                    for row in body.get('opmr_invsr_trde_upper',[]):
                        code = str(row.get('stk_cd') or '').split('_')[0]
                        raw = row.get('netslmt')
                        if not code or raw in (None,''):continue
                        value = abs(to_number(raw)) / (100 if mode=='1' else 1) * (1 if side=='1' else -1)
                        items[code] = {'code':code,'name':row.get('stk_nm',''),'net':value}
                    cont = response.headers.get('cont-yn','N').upper()
                    cursor = response.headers.get('next-key','')
                    if cont != 'Y':break
                    if not cursor or cursor in seen or len(seen)>=100:
                        raise RuntimeError('잠정 수급 연속조회가 완료되지 않았습니다.')
                    seen.add(cursor);time.sleep(0.5)
                groups[orgn] = sorted(items.values(),key=lambda item:(-abs(item['net']),item['code']))
                if orgn=='9000':time.sleep(0.5)
            return {'groups':groups,'mode':mode,'side':side,'note':'장중 잠정치로 확정 수급과 다를 수 있습니다.'}
        try:
            data = request_all(cached_token())
        except Exception:
            _token_cache['token'] = None
            data = request_all(cached_token())
        if mode == '1': data['updated_at'] = record_intraday_groups(data['groups'],side)
        _intraday_investor_cache[key] = {'ts':time.time(),'data':data}
        return data


# 서빙 허용 HTML 파일: 경로 -> 파일명
PAGES = {'/': 'index.html', '/index.html': 'index.html'}


def load_file(name):
    with open(os.path.join(BASE_DIR, name), 'r', encoding='utf-8') as f:
        return f.read()


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 30

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in PAGES:
            try:
                body = load_file(PAGES[path]).encode('utf-8')
            except FileNotFoundError:
                self.send_error(500, f'{PAGES[path]} not found')
                return
            self._send(body, 'text/html; charset=utf-8')
        elif path == '/api/netprps':
            qs = parse_qs(parsed.query)
            mkey = (qs.get('mrkt', [MARKETS[0]['key']])[0])
            if mkey not in MARKET_BY_KEY:
                mkey = MARKETS[0]['key']
            body = json.dumps(build_payload(mkey), ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/summary':
            body = json.dumps(build_summary(), ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/overseas':
            try:
                payload = PUBLIC_CACHE.get('overseas:' + _nasdaq_session_date(now_kst()), build_overseas_summary, 60)
            except Exception as error:
                payload = {'error': str(error)}
            self._send(json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        elif path == '/api/amount_previous':
            qs = parse_qs(parsed.query)
            try:
                payload = build_amount_previous(qs.get('code', [''])[0])
            except Exception as e:
                payload = {'amount_eok': None, 'error': str(e)}
            self._send(json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')
        elif path == '/api/amount_rank':
            qs = parse_qs(parsed.query)
            try:
                more = qs.get('cont', ['N'])[0] == 'Y'
                exclude = qs.get('exclude_etf_etn', ['0'])[0] == '1'
                if more:
                    payload = build_amount_rank('Y', qs.get('next', [''])[0], exclude_etf_etn=exclude)
                else:
                    payload = PUBLIC_CACHE.get(f'amount:{int(exclude)}',
                                               lambda: build_amount_rank(exclude_etf_etn=exclude), 30)
            except Exception as e:
                payload = {'items': [], 'cont': 'N', 'next': '', 'error': str(e)}
            self._send(json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                       'application/json; charset=utf-8')
        elif path.rstrip('/') == '/api/widget/rank':   # 프록시가 끝에 / 를 붙여도 응답
            # 외부(위젯) 공개용: 인증 없음, 순위만, 항상 200, 캐시만 읽어 즉시 응답.
            body = json.dumps(widget_rank_payload(), ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8', public=True)
        elif path == '/api/rank':
            try:
                payload = PUBLIC_CACHE.get('rank', build_rank, 30)
            except Exception as e:
                payload = {'items': [], 'error': str(e)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/prm_upper':
            qs = parse_qs(parsed.query)
            mkey = (qs.get('mrkt', [MARKETS[0]['key']])[0])
            if mkey != 'all' and mkey not in MARKET_BY_KEY:
                mkey = MARKETS[0]['key']
            side = qs.get('tp', ['2'])[0]
            if side not in ('1', '2'):
                side = '2'
            try:
                payload = PUBLIC_CACHE.get(f'prm:{mkey}:{side}', lambda: build_prm_upper(mkey, side), 5)
            except Exception as e:
                payload = {'market': mkey, 'side': side, 'items': [], 'error': str(e)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/candles':
            qs = parse_qs(parsed.query)
            code = (qs.get('code', [''])[0] or '').split('_')[0].strip()
            tf = qs.get('tf', ['D'])[0]
            if tf not in _CANDLE_TF:
                tf = 'D'
            if not code:
                payload = {'code': '', 'tf': tf, 'items': [], 'error': '종목코드 없음'}
            else:
                try:
                    payload = build_candles(code, tf, cont_yn=qs.get('cont', ['N'])[0], next_key=qs.get('next', [''])[0], latest_only=qs.get('latest', ['0'])[0] == '1')
                except Exception as e:
                    payload = {'code': code, 'tf': tf, 'items': [], 'error': str(e)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/intraday_investor_history':
            qs = parse_qs(parsed.query)
            try:
                payload = build_intraday_history(qs.get('code',[''])[0],qs.get('orgn',['9000'])[0],qs.get('side',['1'])[0])
            except Exception as error:
                payload = {'items':[],'error':str(error)}
            body = json.dumps(payload,ensure_ascii=False).encode('utf-8')
            self._send(body,'application/json; charset=utf-8')
        elif path == '/api/intraday_investors':
            qs = parse_qs(parsed.query)
            try:
                payload = build_intraday_investors(qs.get('side',['1'])[0],qs.get('mode',['2'])[0])
            except Exception as error:
                payload = {'groups':{},'error':str(error)}
            body = json.dumps(payload,ensure_ascii=False).encode('utf-8')
            self._send(body,'application/json; charset=utf-8')
        elif path == '/api/alert_prices':
            qs = parse_qs(parsed.query)
            try:
                payload = build_alert_prices([code.upper() for code in qs.get('codes',[''])[0].split(',') if code])
            except Exception as error:
                payload = {'items':[], 'error':str(error)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/etf_quotes':
            try:
                payload = build_etf_quotes()
            except Exception as error:
                payload = {'items':[], 'error':str(error)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/stock_memo':
            qs = parse_qs(parsed.query)
            try:
                payload = build_stock_memo(qs.get('code',[''])[0])
            except Exception as error:
                payload = {'memo':'', 'error':str(error)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/stock_investors':
            qs = parse_qs(parsed.query)
            try:
                payload = build_stock_investors(qs.get('code',[''])[0], qs.get('cont',['N'])[0], qs.get('next',[''])[0], qs.get('mode',['1'])[0])
            except Exception as error:
                payload = {'items':[], 'error':str(error)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/credit_ratio':
            qs = parse_qs(parsed.query)
            code = qs.get('code', [''])[0]
            try:
                payload = build_credit_ratio(code)
            except Exception as error:
                payload = {'code':code, 'ratio':None, 'error':str(error)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/stock':
            qs = parse_qs(parsed.query)
            q = qs.get('q', [''])[0]
            hit = None
            try:
                hit = search_stock(q)
            except Exception:
                hit = None
            body = json.dumps(hit or {'code': '', 'name': ''}, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        elif path == '/api/program':
            qs = parse_qs(parsed.query)
            stk = (qs.get('stk', ['005930'])[0] or '005930').strip()[:20]
            cont = qs.get('cont', ['N'])[0]
            nkey = qs.get('next', [''])[0]
            amt = qs.get('amt', ['1'])[0]
            if amt not in ('1', '2'):
                amt = '1'
            try:
                payload = build_program(stk, cont, nkey, amt)
            except Exception as e:
                payload = {'stk_cd': stk, 'name': '', 'series': [], 'cont': 'N', 'next': '', 'error': str(e)}
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._send(body, 'application/json; charset=utf-8')
        else:
            self.send_error(404, 'Not Found')

    def _send(self, body, content_type, public=False):
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if public:
            self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def poller_thread():
    # 어떤 이유로 run_loop가 빠져나와도 수집이 영구 정지하지 않도록 재시작한다.
    while True:
        try:
            run_loop(POLL_CONF['interval'], POLL_CONF['start_h'], POLL_CONF['end_h'])
        except BaseException as e:
            print(f'[수집 스레드 재시작] {type(e).__name__}: {e}')
        time.sleep(60)


def main():
    args = sys.argv[1:]
    port = int(get_opt(args, '--port', str(PORT)))
    POLL_CONF['interval'] = int(get_opt(args, '--loop', '60') or '60')
    POLL_CONF['start_h'] = int(get_opt(args, '--start', '8'))
    POLL_CONF['end_h'] = int(get_opt(args, '--end', '20'))

    if '--reset' in args:
        today = now_kst().strftime('%Y-%m-%d')
        for m in MARKETS:
            path = snapshot_path(m['key'], today)
            if os.path.exists(path):
                os.remove(path)
                print(f"오늘자 누적 파일 초기화: {os.path.basename(path)}")

    # 수집 스레드 (--no-collect 면 서버만 실행)
    collecting = '--no-collect' not in args
    if collecting:
        threading.Thread(target=poller_thread, daemon=True).start()
        threading.Thread(target=amount_surge_scheduler, daemon=True).start()
        threading.Thread(target=investor_close_scheduler, daemon=True).start()

    # 외부 API 예열은 HTTP 포트 바인딩을 지연시키지 않는다.
    if collecting:
        threading.Thread(target=warm_public_data, daemon=True).start()

    with ThreadingHTTPServer(('', port), Handler) as httpd:
        threading.Thread(target=notify_server_started, daemon=True).start()
        print(f'>>> 추이 서버 실행: http://localhost:{port}  (JSONL 수집 {"ON" if collecting else "OFF"})')
        print('>>> 브라우저는 60초마다 /api/netprps 를 요청해 화면을 갱신합니다.')
        print('>>> 종료하려면 Ctrl+C')
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print('\n>>> 서버를 종료합니다.')


if __name__ == '__main__':
    main()

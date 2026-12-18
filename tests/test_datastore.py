"""중앙저장소(MarketDataStore) 테스트 — 포지션(baseline+C01+재동기화)·미체결 캐시·체결 누적.

2단계: broker에 있던 포지션/미체결 로직이 저장소로 이전됨 → 여기서 검증한다.
"""

from trdbot.datastore import MarketDataStore
from trdbot.realtime_feed import RealtimeFeed


class FakeApi:
    def __init__(self, bal=None, orders=None):
        self._bal = bal or []
        self._orders = orders or []
        self.chegb_used: list[str] = []
        self.balance_calls = 0

    def get_balance(self):
        self.balance_calls += 1
        return {"t0441OutBlock1": self._bal}

    def get_unfilled_orders(self, code="", chegb="2"):
        self.chegb_used.append(chegb)
        return {"t0434OutBlock1": self._orders}


class FakeFeed:
    def __init__(self, fills=None, net=0, seen=True):
        self._f = fills or []
        self._net = net
        self._seen = seen

    def fills(self):
        return list(self._f)

    def c01_state(self):
        return (self._seen, self._net)


def _bal(qty, medosu="매수"):
    return [{"expcode": "A7567000", "jqty": str(qty), "medosu": medosu}]


def _oo(ordno=1, rem=2):
    return [{"ordno": ordno, "expcode": "A7567000", "medosu": "매수", "ordrem": rem, "price": "1531.0"}]


# ── 포지션: feed 없으면 t0441, 있으면 baseline+C01, 주기 재동기화 ──
def test_포지션_feed없으면_매번_t0441():
    api = FakeApi(bal=_bal(3))
    s = MarketDataStore(api, code_prefix="A756")   # feed=None
    assert s.net_position() == 3
    assert s.net_position() == 3
    assert api.balance_calls == 2          # 매번 t0441(기존 동작)


def test_포지션_시작값_더하기_C01증감_폴링없음():
    api = FakeApi(bal=_bal(2))             # 시작 +2
    feed = FakeFeed(net=0)
    s = MarketDataStore(api, code_prefix="A756", feed=feed, clock=lambda: 0.0, resync_sec=30)
    assert s.net_position() == 2           # baseline=2, net=0
    feed._net = 3
    assert s.net_position() == 5           # 2 + (3−0)
    feed._net = 1
    assert s.net_position() == 3           # 2 + (1−0)
    assert api.balance_calls == 1          # 그동안 t0441 폴링 안 함


def test_재실행으로_피드가_바뀌면_잔고를_다시_앵커():
    # 시동: 잔고 10 앵커(피드 없음) → Ready: 피드1에서 +6 체결 → 정지 → Ready: 새 피드(누적 0).
    # 시작값을 그대로 쓰면 10으로 보여 체결 6이 빠진다 → 피드 교체 시 잔고(16)로 다시 앵커해야 함.
    api = FakeApi(bal=_bal(10))
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0)
    s.refresh()                            # 시동 시 모니터 초기 조회
    feed1 = FakeFeed(net=0)
    s.set_feed(feed1)
    assert s.net_position() == 10
    feed1._net = 6
    assert s.net_position() == 16          # 실행 중 체결 반영
    api._bal = _bal(16)                    # 실제 잔고도 16
    s.set_feed(FakeFeed(net=0))            # 재실행 — 새 피드는 0부터
    assert s.net_position() == 16          # 10으로 돌아가면 안 됨


class FakeNightApi:
    def __init__(self, rows):
        self._rows = rows
        self.calls = 0

    def get_balance(self):
        self.calls += 1
        return {"CCENQ90200OutBlock3": self._rows}


def _night_rows(qty, side="매수"):
    return [{"FnoIsuNo": "A7567000", "UnsttQty": qty, "BnsTpNm": side}]


def _sess_store(day_qty, night_qty):
    sess = {"s": "day"}
    api, napi = FakeApi(bal=_bal(day_qty)), FakeNightApi(_night_rows(night_qty))
    feed = FakeFeed(net=0)
    s = MarketDataStore(api, code_prefix="A756", feed=feed, clock=lambda: 0.0,
                        night_api=napi, session=lambda: sess["s"])
    seen = []
    s.on_session_mismatch = lambda kind, prev, net: seen.append((kind, prev, net))
    return s, sess, feed, api, napi, seen


def test_주간에서_야간_넘어가면_야간잔고로_다시_앵커():
    s, sess, feed, api, napi, seen = _sess_store(day_qty=10, night_qty=13)
    assert s.net_position() == 10          # 주간 t0441
    feed._net = 3
    assert s.net_position() == 13          # 주간 체결 +3
    sess["s"] = "closed"
    assert s.net_position() == 13          # 장 사이: 같은 t0441 기준 → 재조회 없음
    assert api.balance_calls == 1
    sess["s"] = "night"
    assert s.net_position() == 13          # 야간잔고 13으로 다시 앵커
    assert napi.calls == 1
    assert seen == []                      # 일치 → 알림 없음
    feed._net = 5
    assert s.net_position() == 15          # 이후 야간 체결(C02)만 더함
    assert napi.calls == 1                 # 야간 중엔 다시 조회 안 함


def test_야간에서_주간_넘어가도_다시_앵커():
    s, sess, feed, api, napi, seen = _sess_store(day_qty=7, night_qty=7)
    sess["s"] = "night"
    assert s.net_position() == 7
    sess["s"] = "day"
    assert s.net_position() == 7
    assert api.balance_calls == 1 and napi.calls == 1
    assert seen == []


def test_장사이_closed면_직전기준_유지_다음장_열릴때만_전환():
    # 야간 끝(06:00) → closed: 아직 주간장 안 열림 → t0441 부르지 않고 야간 기준 유지.
    s, sess, feed, api, napi, seen = _sess_store(day_qty=7, night_qty=7)
    sess["s"] = "night"
    assert s.net_position() == 7
    sess["s"] = "closed"
    assert s.net_position() == 7
    assert api.balance_calls == 0 and napi.calls == 1   # 전환 없음
    sess["s"] = "day"                                    # 주간장이 실제로 열림
    assert s.net_position() == 7
    assert api.balance_calls == 1


def test_세션전환_잔고가_다르면_알림_새잔고사용():
    s, sess, feed, api, napi, seen = _sess_store(day_qty=10, night_qty=4)
    assert s.net_position() == 10
    sess["s"] = "night"
    assert s.net_position() == 4           # 잔고가 진실 → 새 값
    assert seen == [("night", 10, 4)]      # 앱이 알람 + 주문 중지


def test_같은_피드_재연결이면_다시_앵커_안함():
    api = FakeApi(bal=_bal(4))
    feed = FakeFeed(net=0)
    s = MarketDataStore(api, code_prefix="A756", feed=feed, clock=lambda: 0.0)
    s.net_position()
    s.set_feed(feed)
    s.net_position()
    assert api.balance_calls == 1


def test_포지션_주기경과해도_자동재동기화안함():
    # 자동 t0441 재조회는 끔(체결 직후 stale 조회가 실포지션 덮어써 오버슛 유발) → C01만으로 추적.
    api = FakeApi(bal=_bal(5))
    feed = FakeFeed(net=0)
    clk = {"t": 0.0}
    s = MarketDataStore(api, code_prefix="A756", feed=feed, clock=lambda: clk["t"], resync_sec=30)
    assert s.net_position() == 5           # 최초 1회만 앵커(baseline=5)
    assert api.balance_calls == 1
    clk["t"] = 31                          # 주기 경과해도
    feed._net = 1
    assert s.net_position() == 6           # 재동기화 안 함: 5 + (1−0) = 6 (실시간 C01)
    assert api.balance_calls == 1          # t0441 다시 안 읽음


def test_포지션_수동조회로만_재동기화():
    # 사용자 [Idle조회] → resync_position → 다음 net_position에서만 t0441 재동기화.
    api = FakeApi(bal=_bal(5))
    feed = FakeFeed(net=0)
    s = MarketDataStore(api, code_prefix="A756", feed=feed, clock=lambda: 0.0, resync_sec=30)
    assert s.net_position() == 5
    feed._net = 1
    assert s.net_position() == 6           # 자동 재동기화 없음
    api._bal = _bal(6)                     # 이제 t0441도 6을 반영
    s.resync_position()                    # 사용자 조회 요청
    assert s.net_position() == 6           # 재동기화: baseline=6, baseline_net=1 → 6+(1−1)
    assert api.balance_calls == 2          # 조회 때만 t0441 읽음


# ── 미체결: 캐시(변동/주기/무효화 때만 재조회), exec 형식, 정정 방향 ──
def test_미체결_캐시_변동없으면_재조회안함():
    api = FakeApi(orders=_oo())
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0, resync_sec=30)
    s.open_orders_exec()
    s.open_orders_exec()
    s.open_orders_exec()
    assert api.chegb_used == ["2"]         # 첫 조회만, 이후 캐시(미체결 chegb=2)


def test_미체결_캐시_무효화하면_재조회():
    api = FakeApi(orders=_oo())
    clk = {"t": 0.0}
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: clk["t"], resync_sec=30)
    s.open_orders_exec()
    s.invalidate_open_orders()
    clk["t"] = 1.5                      # 재조회 최소간격(1초) 지난 뒤
    s.open_orders_exec()
    assert api.chegb_used == ["2", "2"]


def test_force_open_refetch_쓰로틀무시_즉시재조회():
    # 체결 직후 — 최소간격 안이어도 force면 즉시 t0434 재조회(다음 주문 바로 나가게)
    api = FakeApi(orders=_oo())
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0, resync_sec=30)
    s.open_orders_exec()               # 1회
    s.force_open_refetch()             # 체결 직후
    s.open_orders_exec()               # 같은 시각(0초)이지만 force → 재조회
    assert api.chegb_used == ["2", "2"]


def test_미체결_캐시_무효화해도_최소간격안엔_재조회안함():
    # 체결 연타 보호 — 더러워도 최소간격(1초) 안에선 t0434 재조회 안 함
    api = FakeApi(orders=_oo())
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0, resync_sec=30)
    s.open_orders_exec()               # 1회
    s.invalidate_open_orders()
    s.open_orders_exec()               # 같은 시각(0초) → 최소간격 안 → 재조회 안 함
    assert api.chegb_used == ["2"]      # 여전히 1회


def test_미체결_캐시_30초경과_재동기화():
    api = FakeApi(orders=_oo())
    clk = {"t": 0.0}
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: clk["t"], resync_sec=30)
    s.open_orders_exec()
    clk["t"] = 31
    s.open_orders_exec()
    assert len(api.chegb_used) == 2


def test_미체결_exec형식_종목·잔량·정정방향():
    rows = [
        {"ordno": 1, "expcode": "A7567000", "medosu": "매수", "ordrem": 2, "price": "1531.0"},
        {"ordno": 2, "expcode": "A7567000", "medosu": "매수정정", "ordrem": 1, "price": "1532.0"},
        {"ordno": 3, "expcode": "A7567000", "medosu": "매도정정", "ordrem": 3, "price": "1538.0"},
        {"ordno": 4, "expcode": "B1234000", "medosu": "매수", "ordrem": 5, "price": "1000.0"},
        {"ordno": 5, "expcode": "A7567000", "medosu": "매수", "ordrem": 0, "price": "1530.0"},
    ]  # 4=다른종목, 5=잔량0 → 제외
    s = MarketDataStore(FakeApi(orders=rows), code_prefix="A756")
    oo = s.open_orders_exec()
    assert {o["ordno"] for o in oo} == {"1", "2", "3"}   # 우리종목·잔량>0만
    by = {o["ordno"]: o["side"] for o in oo}
    assert by["2"] == "buy"      # 매수정정 → buy
    assert by["3"] == "sell"     # 매도정정 → sell


# ── 이중주문 방지: 막 낸 주문 in-flight(t0434 반영 전) ──
def test_막낸주문_t0434미반영이어도_inflight로_보임():
    api = FakeApi(orders=[])   # t0434 아직 비어있음(반영 지연)
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0)
    s.note_placed("5001", "buy", 3, 1380.3)
    oo = s.open_orders_exec()
    assert any(o["ordno"] == "5001" and o["side"] == "buy" and o["remaining"] == 3 for o in oo)


def test_pending_t0434반영되면_중복없음():
    rows = [{"ordno": "5001", "expcode": "A7567000", "medosu": "매수", "ordrem": 3, "price": "1380.3"}]
    api = FakeApi(orders=rows)
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0)
    s.note_placed("5001", "buy", 3, 1380.3)
    oo = s.open_orders_exec()
    assert [o["ordno"] for o in oo].count("5001") == 1   # t0434 것만, 중복 카운트 없음


def test_pending_C01체결되면_제거():
    # t0434에 뜨기 전 체결되면(C01) pending 제거 — 무한 in-flight(쌓임) 방지
    api = FakeApi(orders=[])
    feed = FakeFeed(fills=[{"ordno": "00005001", "qty": 3}])   # zero-padded도 매칭
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: 0.0, feed=feed)
    s.note_placed("5001", "buy", 3, 1380.3)
    s.invalidate_open_orders()
    assert not any(o["ordno"] == "5001" for o in s.open_orders_exec())  # 체결완료 → 제거


def test_pending_TTL로는_안지움_통보로만():
    # 시간이 아무리 지나도 pending은 TTL로 안 빠진다 — 체결/취소 통보나 t0434 확인으로만 제거.
    # (통보 두절 시 "미해소"로 남겨 다음 주문을 막기 위함)
    api = FakeApi(orders=[])
    clk = {"t": 0.0}
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: clk["t"], resync_sec=30)
    s.note_placed("5001", "buy", 3, 1380.3)
    assert any(o["ordno"] == "5001" for o in s.open_orders_exec())
    clk["t"] = 1000.0                                                  # 한참 지나도
    s.invalidate_open_orders()
    assert any(o["ordno"] == "5001" for o in s.open_orders_exec())     # 여전히 in-flight(안 빠짐)
    s.apply_fill("5001", 3)                                            # 전량체결 통보 → 제거
    assert not any(o["ordno"] == "5001" for o in s.open_orders_exec())


# ── 실시간 체결 반영: apply_fill ──
def _oo_row(ordno="5001", rem=2):
    return [{"ordno": ordno, "expcode": "A7567000", "medosu": "매수", "ordrem": rem, "price": "1380.3"}]


def test_apply_fill_전량체결_캐시에서_제거():
    s = MarketDataStore(FakeApi(orders=_oo_row(rem=2)), code_prefix="A756", clock=lambda: 0.0)
    s.open_orders()                        # 캐시 채움(5001, 잔량 2)
    s.apply_fill("0000005001", 2)          # 전량체결(zero-padded도 매칭)
    assert s.find_open("5001") is None
    assert not any(o["ordno"] == "5001" for o in s.open_orders_exec())


def test_apply_fill_부분체결_잔량차감():
    s = MarketDataStore(FakeApi(orders=_oo_row(rem=3)), code_prefix="A756", clock=lambda: 0.0)
    s.open_orders()
    s.apply_fill("5001", 1)                # 1 체결 → 잔량 2
    o = next(o for o in s.open_orders_exec() if o["ordno"] == "5001")
    assert o["remaining"] == 2


def test_apply_fill_억제_t0434지연에도_재등장안함():
    clk = {"t": 0.0}
    api = FakeApi(orders=_oo_row(rem=2))   # t0434는 계속 5001 보여줌(반영 지연 가정)
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: clk["t"], resync_sec=30)
    s.open_orders()                        # 캐시 5001
    s.apply_fill("5001", 2)                # 전량체결 → 제거 + 억제(t=0)
    clk["t"] = 1.5                          # 최소간격 지나 재조회됨
    s.invalidate_open_orders()
    assert not any(o["ordno"] == "5001" for o in s.open_orders())   # 억제로 재등장 안 함


# ── 실시간 접수/취소: apply_accept / apply_cancel + O01 파싱 ──
def test_apply_accept_미체결_즉시추가():
    s = MarketDataStore(FakeApi(orders=[]), code_prefix="A756", clock=lambda: 0.0)
    s.apply_accept({"ordno": "5001", "expcode": "A7567000", "medosu": "매수",
                    "ordrem": 3, "price": "1380.3"})
    oo = s.open_orders_exec()
    assert any(o["ordno"] == "5001" and o["side"] == "buy" and o["remaining"] == 3 for o in oo)


def test_apply_cancel_미체결_즉시제거():
    s = MarketDataStore(FakeApi(orders=_oo_row(rem=2)), code_prefix="A756", clock=lambda: 0.0)
    s.open_orders()                        # 캐시 5001
    s.apply_cancel("0000005001")           # H01 ordordno(zero-padded)
    assert s.find_open("5001") is None


def test_parse_accept_신규_정정_취소_구분():
    rt = RealtimeFeed(code="A7567000", account=None, position_prefix="A756")
    # 신규(orgordno=0) → 추가, orgordno=""
    rec = rt._parse_accept({"ordno": "26757", "fnoIsuno": "A7567000", "bnstp": "2",
                            "unercqty": "20", "ordprc": "1544.50", "orgordno": "0"})
    assert rec == {"ordno": "26757", "orgordno": "", "expcode": "A7567000",
                   "medosu": "매수", "ordrem": 20, "price": "1544.50"}
    # 정정(orgordno 있음 + 잔량>0) → 원주문 함께 실어 교체 처리(제외 아님)
    rec2 = rt._parse_accept({"ordno": "26760", "fnoIsuno": "A7567000", "bnstp": "2",
                             "unercqty": "20", "ordprc": "1545.00", "orgordno": "26759"})
    assert rec2["ordno"] == "26760" and rec2["orgordno"] == "26759"
    # 순수 취소(잔량=0) → 제외
    assert rt._parse_accept({"ordno": "26761", "fnoIsuno": "A7567000", "bnstp": "2",
                             "unercqty": "0", "ordprc": "1544.50", "orgordno": "26759"}) is None
    # 다른 종목 → 제외
    assert rt._parse_accept({"ordno": "1", "fnoIsuno": "B1234000", "bnstp": "2",
                             "unercqty": "5", "ordprc": "100", "orgordno": "0"}) is None


def test_cancel_ordno_주간_야간_필드():
    # 정정취소 취소원주문번호: 주간 H01=ordordno, 야간 H02=orgordno (필드명 다름).
    rt = RealtimeFeed(code="A7567000", account=None, position_prefix="A756")
    assert rt._cancel_ordno({"ordordno": "26759"}) == "26759"        # H01(주간)
    assert rt._cancel_ordno({"orgordno": "0000026759"}) == "0000026759"  # H02(야간)
    assert rt._cancel_ordno({}) == ""                                 # 둘 다 없음


def test_apply_accept_정정_원주문_대체():
    # 정정: 원주문(5001) 미체결 캐시에 있음 → 정정 새 주문(5002) 추가하며 원주문 사라짐
    s = MarketDataStore(FakeApi(orders=_oo_row(rem=3)), code_prefix="A756", clock=lambda: 0.0)
    s.open_orders()                        # 캐시에 5001
    s.apply_accept({"ordno": "5002", "orgordno": "5001", "expcode": "A7567000",
                    "medosu": "매수", "ordrem": 3, "price": "1381.0"})
    ords = {o["ordno"] for o in s.open_orders_exec()}
    assert "5002" in ords                  # 정정 새 주문 보임
    assert "5001" not in ords              # 원주문은 대체되어 사라짐


# ── 표시: refresh(미체결만 chegb=2), 종목군 필터 ──
def test_refresh_미체결만_chegb2():
    api = FakeApi(_bal(3), _oo())
    s = MarketDataStore(api, code_prefix="A756")
    s.refresh()
    assert api.chegb_used == ["2"]         # 체결(chegb=0) 안 가져옴 — 미체결만
    assert len(s.positions()) == 1
    assert len(s.open_orders()) == 1


def test_refresh_orders_미체결만_t0441안읽음():
    # 체결 통보마다 호출되는 경로 — 포지션(t0441)은 안 읽고 미체결(t0434)만 (accno 절감)
    api = FakeApi(_bal(3), _oo())
    s = MarketDataStore(api, code_prefix="A756")
    s.refresh_orders()
    assert api.balance_calls == 0         # t0441 안 읽음
    assert api.chegb_used == ["2"]        # 미체결(chegb=2)만
    assert len(s.open_orders()) == 1


def test_refresh_종목군_필터():
    api = FakeApi(
        [{"expcode": "A7567000", "jqty": "1", "medosu": "매수"}, {"expcode": "B1234000"}],
        [{"expcode": "A7567000", "ordrem": 2}, {"expcode": "C9999000", "ordrem": 2}],
    )
    s = MarketDataStore(api, code_prefix="A756")
    s.refresh()
    assert [r["expcode"] for r in s.positions()] == ["A7567000"]
    assert [r["expcode"] for r in s.open_orders()] == ["A7567000"]


# ── 체결: feed에서 읽음, C01 본문 → 체결 행 ──
def test_fills_feed에서_읽음():
    s = MarketDataStore(None, code_prefix="A756", feed=FakeFeed(fills=[{"ordno": "1"}]))
    assert s.fills() == [{"ordno": "1"}]


def test_fills_feed없으면_빈목록():
    assert MarketDataStore(None).fills() == []


def test_체결누적_매수매도_부호():
    rt = RealtimeFeed(code="A7567000", account=None)
    rt._record_fill({"ordno": "5", "expcode": "KR4A75670005",
                     "dosugb": "2", "cheprice": "1380.0"}, 3)    # 매수 +3
    rt._record_fill({"ordno": "6", "expcode": "KR4A75670005",
                     "dosugb": "1", "cheprice": "1381.0"}, -2)   # 매도 -2
    f = rt.fills()
    assert [r["medosu"] for r in f] == ["매수", "매도"]
    assert [r["cheqty"] for r in f] == [3, 2]                    # 절대값(수량)
    assert f[0]["status"] == "체결"


# ── 미체결: 세션별 TR(주간 t0434 / 야간 CCENQ30100) + 전환 시 리셋 (운영로그 2026-11-30) ──
class FakeNightOrdersApi(FakeNightApi):
    def __init__(self, bal_rows=None, hist=None):
        super().__init__(bal_rows or [])
        self.hist = hist or []
        self.hist_calls = 0

    def get_order_history(self, code=""):
        self.hist_calls += 1
        return {"CCENQ30100OutBlock3": self.hist}


def _day_leftovers():
    # 11/30 실제: 주간 종가 동시호가에 낸 매수 10계약 3건 — 장 마감 뒤에도 t0434에 잔량 그대로.
    return [{"ordno": n, "expcode": "A756C000", "medosu": "매수", "ordrem": 10, "price": p}
            for n, p in ((4557, "1325.6"), (4556, "1325.4"), (4554, "1325.2"))]


def _open_sess_store(day_orders, night_hist):
    sess = {"s": "day"}
    t = {"now": 0.0}
    api = FakeApi(orders=day_orders)
    napi = FakeNightOrdersApi(hist=night_hist)
    s = MarketDataStore(api, code_prefix="A756", clock=lambda: t["now"],
                        night_api=napi, session=lambda: sess["s"])
    return s, sess, t, api, napi


def test_주간에서_야간_넘어가면_주간미체결_버리고_야간TR로_조회():
    s, sess, t, api, napi = _open_sess_store(_day_leftovers(), night_hist=[])
    assert len(s.open_orders_exec()) == 3          # 주간: t0434 미체결 3건
    sess["s"] = "closed"                           # 장 사이: 직전(주간) 기준 유지
    t["now"] = 100.0
    s.open_orders_exec()
    assert napi.hist_calls == 0
    sess["s"] = "night"                            # 야간장 열림(JIF)
    t["now"] = 200.0
    assert s.open_orders_exec() == []              # 주간 주문 버림 + 야간 조회 결과 없음
    assert napi.hist_calls == 1
    n_t0434 = len(api.chegb_used)
    t["now"] = 300.0
    s.invalidate_open_orders()
    s.open_orders_exec()
    assert len(api.chegb_used) == n_t0434          # 야간 중엔 t0434 안 부름


def test_야간_재시작해도_t0434_안씀():
    # 11/30 20:48 재실행: 새 저장소가 야간에 바로 뜨면 처음부터 CCENQ30100.
    s, sess, t, api, napi = _open_sess_store(_day_leftovers(), night_hist=[])
    sess["s"] = "night"
    assert s.open_orders_exec() == []
    assert api.chegb_used == [] and napi.hist_calls == 1


def test_야간_미체결_CCENQ30100_정규화():
    hist = [
        {"OrdNo": "0000000123", "FnoIsuNo": "A756C000", "BnsTpNm": "매수", "OrdQty": 2,
         "ExecQty": 0, "UnercQty": 2, "OrdPrc": "1330.10", "OrdTime": "180501000"},
        {"OrdNo": "124", "FnoIsuNo": "A756C000", "BnsTpCode": "1", "OrdQty": 2,
         "ExecQty": 1, "UnercQty": 1, "OrdPrc": "1330.30"},
        {"OrdNo": "124", "FnoIsuNo": "A756C000", "BnsTpCode": "1", "OrdQty": 2,
         "ExecQty": 0, "UnercQty": 2, "OrdPrc": "1330.30"},           # 같은 주문의 이전 행
        {"OrdNo": "125", "FnoIsuNo": "A756C000", "BnsTpNm": "매수", "UnercQty": 0},   # 체결완료
        {"OrdNo": "126", "FnoIsuNo": "B999C000", "BnsTpNm": "매수", "UnercQty": 5},   # 다른 종목
    ]
    s, sess, t, api, napi = _open_sess_store([], night_hist=hist)
    sess["s"] = "night"
    got = sorted(s.open_orders_exec(), key=lambda o: o["ordno"])
    assert got == [
        {"ordno": "123", "side": "buy", "remaining": 2, "price": 1330.1},
        {"ordno": "124", "side": "sell", "remaining": 1, "price": 1330.3},
    ]


def test_야간에서_주간_넘어가도_미체결_리셋():
    hist = [{"OrdNo": "77", "FnoIsuNo": "A756C000", "BnsTpNm": "매수", "UnercQty": 2, "OrdPrc": "1"}]
    s, sess, t, api, napi = _open_sess_store([], night_hist=hist)
    sess["s"] = "night"
    assert len(s.open_orders_exec()) == 1
    sess["s"] = "day"
    t["now"] = 100.0
    assert s.open_orders_exec() == []              # 야간 주문 버리고 t0434(비어 있음)
    assert api.chegb_used == ["2"]


def test_전환때_봇이_낸_주간_pending도_버림():
    s, sess, t, api, napi = _open_sess_store([], night_hist=[])
    s.open_orders_exec()
    s.note_placed("900", "buy", 2, 1325.0)         # 주간에 낸 주문(통보 못 받음)
    assert len(s.open_orders_exec()) == 1
    sess["s"] = "night"
    assert s.open_orders_exec() == []


def test_주문없음_02259면_미체결에서_빼고_다시_안받음():
    s, sess, t, api, napi = _open_sess_store(_day_leftovers(), night_hist=[])
    assert len(s.open_orders_exec()) == 3
    s.drop_dead_order("4557")
    t["now"] = 100.0
    s.invalidate_open_orders()
    ids = {o["ordno"] for o in s.open_orders_exec()}
    assert ids == {"4556", "4554"}                 # t0434가 또 줘도 #4557은 제외


def test_야간_미체결조회_실패해도_주문_안막힘():
    class Boom(FakeNightOrdersApi):
        def get_order_history(self, code=""):
            raise RuntimeError("CCENQ30100 실패")

    sess = {"s": "night"}
    s = MarketDataStore(FakeApi(orders=_day_leftovers()), code_prefix="A756", clock=lambda: 0.0,
                        night_api=Boom(), session=lambda: sess["s"])
    assert s.open_orders_exec() == []              # 예외 없이 빈 목록(t0434로 폴백도 안 함)
    s.note_placed("7001", "buy", 2, 1330.0)
    assert [o["ordno"] for o in s.open_orders_exec()] == ["7001"]   # 봇 주문은 추적


def test_잔고는_연도가_다른_월물도_합산():
    from trdbot.app import usd_futures_family
    master = [{"shcode": "A756C000", "hname": "미국달러 F 202612"},
              {"shcode": "A7571000", "hname": "미국달러 F 202701"}]
    bal = [{"expcode": "A756C000", "jqty": "105", "medosu": "매수"},
           {"expcode": "A7571000", "jqty": "120", "medosu": "매수"},
           {"expcode": "A0166000", "jqty": "9", "medosu": "매수"}]    # 다른 상품 제외
    s = MarketDataStore(FakeApi(bal=bal), code_prefix=usd_futures_family(master))
    assert s.net_position() == 225

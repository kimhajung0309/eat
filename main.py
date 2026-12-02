from arduino.app_utils import Bridge, App

import time
import csv
import os
import math
import traceback
from collections import deque
from statistics import median

from datetime import datetime, timedelta

# ==================== 시스템 설정 ====================

SLOT_COUNT = 4
MAX_DAYS = 30

# 임시 감지 기준: 실제 빈 칸과 식품이 있는 칸의 거리로 보정할 것.
FOOD_THRESHOLD_MM = 390
EMPTY_CONFIRM_COUNT = 3

CSV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fridge_test.csv")
# 테스트 조건에 따라 normal / boundary / endurance 중 하나로 변경.
SCENARIO = "normal"
CSV_FIELDS = ("time", "status", "ms", "scenario", "mode", "detail")
last_uptime = None
last_move_code = ""
last_move_reason = ""
last_io_notice = {}

SAMPLE_INTERVAL = 0.1
DOOR_CLOSE_DELAY = 1.0
DEBOUNCE_TIME = 0.3

# 홀센서 흔들림 보정

HALL_LOST_TIMEOUT = 2.0
HALL_STABLE_TIME = 0.2

# 가변저항 설정

POT_IDLE_TIMEOUT = 3.0

# 10-bit ADC (0~1023). 작은 노이즈는 조작으로 판단하지 않는다.
POT_CHANGE_THRESHOLD = 24
POT_ACTIVE_THRESHOLD = 20
POT_MEDIAN_WINDOW = 5
POT_CONFIRM_SAMPLES = 2
POT_DAY_HYSTERESIS = 6

# ToF 디버깅

DEBUG_TOF = True
DEBUG_INTERVAL = 0.5

# ==================== 시스템 상태 ====================

slots = [None, None, None, None]

current_slot = 0

previous_next = False
previous_confirm = False
previous_door = None

last_next_time = 0
last_confirm_time = 0

door_closed_time = None

auto_rotated = False

position_valid = True
initialized = False
hall_waiting = False

last_display = None

empty_count = 0
last_debug_time = 0

hall_lost_since = None
hall_stable_since = None
hall_warning = False

previous_tof_error = None

# 가변저항 상태

previous_pot_raw = None  # 마지막 확정된 조작 기준값
pot_samples = deque(maxlen=POT_MEDIAN_WINDOW)
pot_direction = 0
pot_move_count = 0

last_pot_change_time = 0

editing_days = False

selected_days = 0

# ==================== CSV 초기화 ====================

def stamp():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")

def elapsed(start):
    return round((time.monotonic() - start) * 1000, 1)

def append_log(status=None, ms="", mode="", detail=""):
    try:
        with open(CSV_PATH, "a+", newline="", encoding="utf-8") as f:
            f.seek(0)
            header = next(csv.reader(f), None)
            if header is not None and header != list(CSV_FIELDS):
                raise ValueError("CSV 헤더 불일치: 기존 기록 보존")
            f.seek(0, os.SEEK_END)
            writer = csv.writer(f)
            if header is None:
                writer.writerow(CSV_FIELDS)
            if status is not None:
                writer.writerow((stamp(), status, ms, SCENARIO, mode, detail))
    except (OSError, ValueError, csv.Error) as e:
        now = time.monotonic()
        if now - last_io_notice.get(CSV_PATH, -100) >= 3:
            print(f"[CSV 오류] {CSV_PATH}: {e} (동작 계속)", flush=True)
            last_io_notice[CSV_PATH] = now


def init_csv():
    global CSV_PATH
    # App data is preferred; /tmp is a writable emergency fallback.
    for path in (CSV_PATH, "/tmp/fridge_test.csv"):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a+", newline="", encoding="utf-8") as f:
                f.seek(0)
                header = next(csv.reader(f), None)
                if header is None:
                    csv.writer(f).writerow(CSV_FIELDS)
                elif header != list(CSV_FIELDS):
                    raise ValueError("CSV 헤더 불일치: 기존 파일 보존")
            CSV_PATH = path
            print(f"[CSV 생성 성공] {CSV_PATH}", flush=True)
            print(f"[분석 명령] python3 /app/python/summarize.py {CSV_PATH}", flush=True)
            if path.startswith("/tmp/"):
                print("[주의] 임시 저장 경로입니다. Stop 전에 CSV를 백업하세요.", flush=True)
            return
        except (OSError, ValueError, csv.Error) as e:
            print(f"[CSV 초기화 실패] {path}: {e}", flush=True)
    print("[CSV 오류] 저장 위치를 확인하세요. 냉장고 동작은 계속합니다.", flush=True)

# ==================== 센서 상태 읽기 ====================

def parse_status(result):
    values = list(map(int, result.split(",")))
    if len(values) not in (8, 9):
        raise ValueError(f"센서 데이터 형식 오류: {result!r}")
    d, _mcu_food, days, door, hall, nxt, confirm, pot = values[:8]
    # 거리 기준을 Python에서 통일하여 MCU 코드 수정 없이 보정 가능.
    if d == 0 or d > 2000:
        d = -102
    food = -1 if d < 0 else int(d < FOOD_THRESHOLD_MM)
    return dict(distance=d, food=food, days=days, door=bool(door), hall=bool(hall),
                next=bool(nxt), confirm=bool(confirm), pot_raw=pot,
                uptime=values[8] if len(values) == 9 else "")

class StatusError(Exception):
    pass

def safe_call(name, *args, validator=None):
    # 읽기와 화면 표시만 재시도. 모터 회전은 절대 재전송하지 않는다.
    error = ""
    for attempt in range(1, 4):
        attempt_start = time.monotonic()
        try:
            result = Bridge.call(name, *args)
            if validator is not None:
                result = validator(result)
            return True, result, attempt, error
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            print(f"[Bridge {name}] {attempt}/3: {error}", flush=True)
            append_log("fail", elapsed(attempt_start), "bridge_attempt",
                       f"{name} {attempt}/3: {error}")
            if attempt < 3:
                time.sleep(0.2)
    return False, None, 3, error

def get_status():
    global last_uptime
    start = time.monotonic()
    ok, status, attempts, error = safe_call("get_status", validator=parse_status)
    ms = elapsed(start)
    if not ok:
        append_log("fail", ms, "sensor_read", error)
        raise StatusError(error)
    distance = status["distance"]
    append_log("ok" if distance >= 0 else "fail", ms, "sensor_read",
               f"ToF={distance}" if distance < 0 else "")
    uptime = status["uptime"]
    if isinstance(uptime, int) and uptime >= 0:
        if last_uptime is not None and uptime < last_uptime:
            # millis() wraps after about 49.7 days; do not count ordinary wrap.
            if not (last_uptime > 0xF0000000 and uptime < 0x0FFFFFFF):
                append_log("fail", "", "mcu_reset_suspected", "MCU 가동 시간 감소: 재부팅 의심")
        last_uptime = uptime
    return status

# ==================== ToF 디버깅 ====================

def print_tof_status(distance, food):

    global last_debug_time
    global previous_tof_error
    errors = {
        -100: "센서 초기화 실패",
        -101: "측정 시간 초과",
        -102: "비정상 거리값",
        -103: "회전 중 측정 중단",
        -104: "I2C 연결 실패"
    }
    error = distance if distance < 0 else None
    if error != previous_tof_error:
        if error is not None:
            print(
                f"[ToF 오류 {error}] "
                f"{errors.get(error, '알 수 없는 오류')}",
                flush=True
            )
        else:
            print(
                "[ToF] 센서 정상 복구",
                flush=True
            )
        previous_tof_error = error
    if not DEBUG_TOF:
        return
    now = time.monotonic()
    if now - last_debug_time < DEBUG_INTERVAL:
        return
    last_debug_time = now
    if distance < 0:
        print(
            f"[ToF 오류 {distance}] "
            f"{errors.get(distance, '알 수 없는 오류')}",
            flush=True
        )
    else:
        food_text = (
            "식품 있음"
            if food == 1
            else "식품 없음"
        )
        print(
            f"[ToF] {distance} mm / "
            f"{distance / 10:.1f} cm / "
            f"{food_text}",
            flush=True
        )

# ==================== LED 매트릭스 ====================

def display_number(number):
    global last_display
    number = max(0, min(MAX_DAYS, number))
    if last_display != number:
        ok, _, _, _ = safe_call("show_number", number)
        if ok:
            last_display = number

def display_error():
    global last_display
    if last_display != "ERROR":
        ok, _, _, _ = safe_call("show_error")
        if ok:
            last_display = "ERROR"

def display_moving():
    global last_display
    if last_display != "MOVING":
        ok, _, _, _ = safe_call("show_moving")
        if ok:
            last_display = "MOVING"

# ==================== 남은 소비기한 ====================

def remaining_days(slot):

    food = slots[slot]
    if food is None:
        return 0
    remaining = (
        food["expire_at"] - datetime.now()
    ).total_seconds()
    days = math.ceil(remaining / 86400)
    return max(0, days)

# ==================== 가변저항 상태 초기화 ====================

def reset_pot_edit():
    global previous_pot_raw, last_pot_change_time, editing_days
    global pot_direction, pot_move_count
    previous_pot_raw = None
    pot_samples.clear()
    pot_direction = 0
    pot_move_count = 0
    last_pot_change_time = 0
    editing_days = False


def pot_to_days(raw):
    # 기존 MCU map(raw, 0, 1023, 0, 31)과 같은 변환
    return max(0, min(MAX_DAYS, raw * (MAX_DAYS + 1) // 1023))


def stable_pot_days(raw, current):
    # 날짜 경계에 여유 구간을 두어 숫자가 1일씩 깜빡이는 것을 방지
    while current < MAX_DAYS:
        boundary = ((current + 1) * 1023 + MAX_DAYS) // (MAX_DAYS + 1)
        if raw < boundary + POT_DAY_HYSTERESIS:
            break
        current += 1
    while current > 0:
        boundary = (current * 1023 + MAX_DAYS) // (MAX_DAYS + 1)
        if raw >= boundary - POT_DAY_HYSTERESIS:
            break
        current -= 1
    return current


# ==================== 가변저항 조작 감지 ====================

def update_pot(status, now):
    global previous_pot_raw, last_pot_change_time, editing_days
    global selected_days, pot_direction, pot_move_count

    raw = max(0, min(1023, status["pot_raw"]))

    # 문이 닫혔거나 식품을 읽을 수 없으면 설정 모드를 종료.
    # 다음 정상 상태에서 새 기준값을 잡는다.
    if status["door"] or status["food"] != 1:
        reset_pot_edit()
        return

    # 중앙값 필터: 단발성 튐을 제거한다.
    pot_samples.append(raw)
    filtered = int(median(pot_samples))
    registered = slots[current_slot] is not None

    # 칸 이동/등록/문 열림 직후에는 현재 손잡이 위치를 기준으로만 저장.
    # 기존 식품의 날짜를 덮어쓰거나 설정 모드에 진입하지 않는다.
    if previous_pot_raw is None:
        if len(pot_samples) == 1:
            selected_days = pot_to_days(filtered)
        if len(pot_samples) < POT_MEDIAN_WINDOW:
            return
        previous_pot_raw = filtered
        selected_days = pot_to_days(filtered)
        return

    # 새 식품: 즉시 설정 가능, 숫자만 안정화한다.
    if not registered:
        selected_days = stable_pot_days(filtered, selected_days)
        previous_pot_raw = filtered
        editing_days = False
        return

    # 등록된 식품: 기준값을 매 샘플 갱신하지 않아 천천히 돌려도 감지된다.
    difference = filtered - previous_pot_raw
    threshold = POT_ACTIVE_THRESHOLD if editing_days else POT_CHANGE_THRESHOLD
    direction = 1 if difference >= threshold else -1 if difference <= -threshold else 0
    if direction == 0:
        pot_direction = 0
        pot_move_count = 0
    elif direction == pot_direction:
        pot_move_count += 1
    else:
        pot_direction = direction
        pot_move_count = 1

    if pot_move_count >= POT_CONFIRM_SAMPLES:
        if not editing_days:
            editing_days = True
            selected_days = pot_to_days(filtered)
            print("[설정 모드] 소비기한 변경", flush=True)
        previous_pot_raw = filtered
        last_pot_change_time = now
        pot_move_count = 0
        pot_direction = 0

    if editing_days:
        selected_days = stable_pot_days(filtered, selected_days)
        if now - last_pot_change_time >= POT_IDLE_TIMEOUT:
            editing_days = False
            previous_pot_raw = filtered
            pot_move_count = 0
            pot_direction = 0
            print("[설정 종료] 기존 소비기한 표시", flush=True)

# ==================== 화면 상태 처리 ====================

def update_display(status):

    food = status["food"]
    door = status["door"]
    if food < 0:
        display_error()
    elif food == 0:
        # 기존 제거 판정이 확정되기 전에는 등록된 날짜를 유지.
        display_number(remaining_days(current_slot))
    elif door:
        # 문이 닫힌 경우
        display_number(
            remaining_days(current_slot)
        )
    elif slots[current_slot] is None:
        # 등록되지 않은 식품
        display_number(selected_days)
    elif editing_days:
        # 가변저항 설정 중
        display_number(selected_days)
    else:
        # 평상시 현재 칸의 소비기한 표시
        display_number(
            remaining_days(current_slot)
        )

# ==================== 식품 등록 ====================

def register_food(days, distance):

    now = datetime.now()
    days = max(0, min(MAX_DAYS, days))
    slots[current_slot] = {
        "registered_at": now,
        "expire_at": now + timedelta(days=days),
        "days": days
    }
    print(
        f"[식품 등록/변경] "
        f"{current_slot + 1}번 칸 / {days}일",
        flush=True
    )

# ==================== 식품 제거 ====================

def remove_food(slot, distance):
    global last_display

    if slots[slot] is not None:
        slots[slot] = None
        reset_pot_edit()
        last_display = None  # 다음 화면 갱신 시 0을 확실히 다시 전송
        print(
            f"[식품 제거] {slot + 1}번 칸: 빈 칸 ({distance} mm)",
            flush=True
        )
        print_slots()

# ==================== 소비기한 우선순위 ====================

def find_priority_slot():

    occupied = [
        i for i in range(SLOT_COUNT)
        if slots[i] is not None
    ]
    if not occupied:
        return None
    return min(
        occupied,
        key=lambda i: (
            slots[i]["expire_at"],
            slots[i]["registered_at"]
        )
    )

# ==================== 회전 오류 처리 ====================

def rotation_error(result):

    global position_valid
    global last_display
    position_valid = False
    reset_pot_edit()
    reasons = {
        -1: "회전 중 문 상태 변경",
        -2: "홀센서 감지 시간 초과",
        -3: "기준 위치 오류",
        -4: "회전 중복 오류",
        -5: "확정 버튼으로 회전 중단"
    }
    reason = reasons.get(
        result,
        "알 수 없는 회전 오류"
    )
    print(
        f"[회전 오류] {reason}",
        flush=True
    )
    last_display = None
    display_error()

# ==================== 홀센서 흔들림 보정 ====================

def check_hall_stability(hall, now):

    global hall_lost_since
    global hall_stable_since
    global hall_warning
    global empty_count
    global last_display
    global door_closed_time
    if not hall:
        hall_stable_since = None
        empty_count = 0
        reset_pot_edit()
        if hall_lost_since is None:
            hall_lost_since = now
        if (
            now - hall_lost_since
            >= HALL_LOST_TIMEOUT
        ):
            if not hall_warning:
                print(
                    "[위치 확인] 트레이를 원래 "
                    "자석 위치에 맞춰주세요.",
                    flush=True
                )
                display_error()
                hall_warning = True
                append_log("fail", "", "hall_lost", "자석 미감지 2초 이상")
        return False
    # 자석 감지 복구
    if hall_lost_since is not None:
        if hall_stable_since is None:
            hall_stable_since = now
        if (
            now - hall_stable_since
            < HALL_STABLE_TIME
        ):
            return False
        print(
            "[복구] 홀센서 자석 감지 정상화",
            flush=True
        )
        hall_lost_since = None
        hall_stable_since = None
        hall_warning = False
        empty_count = 0
        last_display = None
        reset_pot_edit()
        if door_closed_time is not None:
            door_closed_time = now
    return True

# ==================== 90도 회전 ====================

def rotate_one(manual):
    global current_slot, last_display, empty_count, hall_lost_since
    global hall_stable_since, position_valid, last_move_code, last_move_reason
    start = time.monotonic()
    origin = current_slot
    target = (origin + 1) % SLOT_COUNT
    success = False
    last_move_code = ""
    last_move_reason = ""
    try:
        if not position_valid:
            last_move_reason = "위치 불명"
            return False
        reset_pot_edit()
        # MCU 자체가 회전 표시, 문 상태 및 제한 시간을 처리한다.
        try:
            last_move_code = result = Bridge.call("rotate90", manual, timeout=15)
        except Exception as e:
            last_move_code = "RPC_ERROR"
            last_move_reason = f"회전 응답 불확실: {e}"
            position_valid = False
            last_display = None
            print(f"[회전 오류] {last_move_reason}", flush=True)
            return False
        if result == 1:
            current_slot = target
            empty_count = 0
            last_display = None
            reset_pot_edit()
            print(f"[현재 위치] {current_slot + 1}번 칸", flush=True)
            success = True
            return True
        if result == 2:
            last_move_reason = "시작 전 자석 미감지"
            hall_lost_since = time.monotonic()
            hall_stable_since = None
            empty_count = 0
            last_display = None
        elif result == 3:
            last_move_reason = "회전 시작 조건 불충족"
            last_display = None
        else:
            last_move_reason = f"회전 오류 {result}"
            rotation_error(result)
        print(f"[회전 보류] {last_move_reason}", flush=True)
        return False
    finally:
        append_log("ok" if success else "fail", elapsed(start),
                   "manual" if manual else "auto_step", last_move_reason)

# ==================== 다음 칸 이동 ====================

def move_next_slot():

    target = (
        current_slot + 1
    ) % SLOT_COUNT
    print(
        f"[수동 회전 시작] "
        f"{current_slot + 1}번 칸 → {target + 1}번 칸",
        flush=True
    )
    if rotate_one(True):
        print(
            "[다음 칸 이동 완료]",
            flush=True
        )
        print_slots()
        time.sleep(0.2)
        return True
    return False

# ==================== 자동 회전 ====================

def _rotate_to(target):

    if target is None:
        return True
    if not position_valid:
        return False
    count = (
        target - current_slot
    ) % SLOT_COUNT
    if count == 0:
        print(
            "[자동 배치] 이미 임박 식품이 앞쪽에 있습니다.",
            flush=True
        )
        return True
    print(
        f"[자동 회전 시작] 목표: {target + 1}번 칸",
        flush=True
    )
    for _ in range(count):
        status = get_status()
        if not status["door"]:
            print(
                "문이 열려 자동 회전을 중단합니다.",
                flush=True
            )
            return False
        if status["food"] < 0:
            print(
                "ToF 오류로 자동 회전을 중단합니다.",
                flush=True
            )
            return False
        if status["confirm"]:
            print(
                "확정 버튼을 놓아주세요.",
                flush=True
            )
            return False
        if not rotate_one(False):
            return False
        time.sleep(0.2)
    print(
        "[자동 회전 완료]",
        flush=True
    )
    return True

def rotate_to(target):
    origin = current_slot
    started = time.monotonic()
    success = False
    reason = ""
    try:
        success = _rotate_to(target)
        if not success:
            reason = "회전 또는 시작 조건 실패"
        return success
    except StatusError as e:
        reason = str(e)
        return False
    finally:
        if target is not None:
            append_log("ok" if success else "fail", elapsed(started),
                       "already_front" if target == origin else "auto", reason)

# ==================== 보관 상태 출력 ====================

def print_slots():

    print(
        "\n========== 보관 상태 ==========",
        flush=True
    )
    for i, food in enumerate(slots):
        front = (
            " [앞쪽]"
            if i == current_slot
            else ""
        )
        if food is None:
            print(
                f"{i + 1}번 칸: 빈 칸{front}",
                flush=True
            )
        else:
            expire = food["expire_at"]
            days = remaining_days(i)
            print(
                f"{i + 1}번 칸: "
                f"{days}일 남음 / "
                f"{expire:%m/%d %H:%M}"
                f"{front}",
                flush=True
            )
    print(
        "==============================\n",
        flush=True
    )

# ==================== 메인 루프 ====================

def loop():

    global previous_next
    global previous_confirm
    global previous_door
    global last_next_time
    global last_confirm_time
    global door_closed_time
    global auto_rotated
    global position_valid
    global initialized
    global empty_count
    global hall_waiting
    global hall_lost_since
    global hall_stable_since
    global hall_warning
    global editing_days
    try:
        status = get_status()
        now = time.monotonic()
        distance = status["distance"]
        food = status["food"]
        door = status["door"]
        hall = status["hall"]
        next_button = status["next"]
        confirm_button = status["confirm"]
        # ==================== ToF 상태 출력 ====================
        if now - last_debug_time >= DEBUG_INTERVAL:
            print(f"[상태] 거리={distance} 식품={food} 홀={int(hall)} 문닫힘={int(door)} 다음={int(next_button)} 확정={int(confirm_button)} 가변={status['pot_raw']} 위치확정={int(initialized and position_valid)}", flush=True)
        print_tof_status(distance, food)
        # ==================== 최초 실행 ====================
        if not initialized:
            previous_next = next_button
            previous_confirm = confirm_button
            if not hall:
                hall_stable_since = None
                if not hall_waiting:
                    print(
                        "[대기] 홀센서에 자석을 맞춰주세요.",
                        flush=True
                    )
                    display_error()
                    hall_waiting = True
                time.sleep(SAMPLE_INTERVAL)
                return
            if hall_stable_since is None:
                hall_stable_since = now
            if (
                now - hall_stable_since
                < HALL_STABLE_TIME
            ):
                time.sleep(SAMPLE_INTERVAL)
                return
            initialized = True
            position_valid = True
            hall_waiting = False
            hall_stable_since = None
            reset_pot_edit()
            print(
                "[성공] 자석 감지 완료",
                flush=True
            )
            print_slots()
        # ==================== 실제 위치 오류 ====================
        if not position_valid:
            display_error()
            time.sleep(SAMPLE_INTERVAL)
            return
        # ==================== 문 상태 확인 ====================
        if door != previous_door:
            empty_count = 0
            reset_pot_edit()
            if door:
                print(
                    "[문 닫힘]",
                    flush=True
                )
                door_closed_time = now
                auto_rotated = False
            else:
                print(
                    "[문 열림]",
                    flush=True
                )
                door_closed_time = None
                auto_rotated = False
            previous_door = door
        # ==================== 홀센서 흔들림 보정 ====================
        if not check_hall_stability(hall, now):
            previous_next = next_button
            previous_confirm = confirm_button
            time.sleep(SAMPLE_INTERVAL)
            return
        # ==================== 식품 제거 확인 ====================
        if food == 0:
            empty_count = min(empty_count + 1, EMPTY_CONFIRM_COUNT)
            # 유효한 거리값으로 연속 미감지가 확인된 경우만 제거
            if empty_count >= EMPTY_CONFIRM_COUNT:
                remove_food(
                    current_slot,
                    distance
                )
        else:
            empty_count = 0
        # ==================== 가변저항 상태 확인 ====================
        update_pot(status, now)
        # ==================== LED 매트릭스 ====================
        update_display(status)
        # ==================== 버튼 입력 확인 ====================
        next_pressed = (
            next_button
            and not previous_next
            and now - last_next_time > DEBOUNCE_TIME
        )
        confirm_pressed = (
            confirm_button
            and not previous_confirm
            and now - last_confirm_time > DEBOUNCE_TIME
        )
        previous_next = next_button
        previous_confirm = confirm_button
        # ==================== 확정 버튼 ====================
        if confirm_pressed:
            last_confirm_time = now
            if door:
                print(
                    "문을 열고 식품을 등록하세요.",
                    flush=True
                )
            elif food == 1:
                if (
                    slots[current_slot] is None
                    or editing_days
                ):
                    register_food(
                        selected_days,
                        distance
                    )
                    # 등록 완료 후 설정 모드 종료
                    reset_pot_edit()
                    display_number(
                        remaining_days(current_slot)
                    )
                    print_slots()
                else:
                    print(
                        "이미 등록된 식품입니다. "
                        "변경하려면 가변저항을 돌려주세요.",
                        flush=True
                    )
            elif food == 0:
                print(
                    "식품이 감지되지 않았습니다.",
                    flush=True
                )
            else:
                print(
                    f"ToF 센서 측정 오류: {distance}",
                    flush=True
                )
        # ==================== 다음 버튼 ====================
        if next_pressed:
            last_next_time = now
            if door:
                print(
                    "문을 열고 다음 버튼을 눌러주세요.",
                    flush=True
                )
            elif confirm_button:
                print(
                    "확정 버튼을 먼저 놓아주세요.",
                    flush=True
                )
            elif food < 0:
                print(
                    f"ToF 센서 오류로 이동할 수 없습니다: "
                    f"{distance}",
                    flush=True
                )
            elif (
                food == 1
                and slots[current_slot] is None
            ):
                print(
                    "현재 식품의 소비기한을 먼저 등록하세요.",
                    flush=True
                )
            elif (
                food == 0
                and slots[current_slot] is not None
            ):
                print(
                    "식품 제거 확인 중입니다.",
                    flush=True
                )
            else:
                # 다음 버튼 한 번으로 다음 자석까지 회전
                reset_pot_edit()
                move_next_slot()
                time.sleep(SAMPLE_INTERVAL)
                return
        # ==================== 문 닫힘 후 자동 회전 ====================
        if (
            door
            and door_closed_time is not None
            and now - door_closed_time >= DOOR_CLOSE_DELAY
            and not auto_rotated
        ):
            if food < 0:
                time.sleep(SAMPLE_INTERVAL)
                return
            if food == 0 and empty_count < EMPTY_CONFIRM_COUNT:
                time.sleep(SAMPLE_INTERVAL)
                return
            if (
                food == 1
                and slots[current_slot] is None
            ):
                print(
                    "미등록 식품이 있습니다. "
                    "문을 열고 등록하세요.",
                    flush=True
                )
                time.sleep(1)
                return
            target = find_priority_slot()
            if target is None:
                print(
                    "[보관 중인 식품 없음]",
                    flush=True
                )
                auto_rotated = True
            else:
                print(
                    f"[자동 배치] {target + 1}번 칸",
                    flush=True
                )
                auto_rotated = True
                if rotate_to(target):
                    empty_count = 0
                    reset_pot_edit()
                    print_slots()
        time.sleep(SAMPLE_INTERVAL)
    except StatusError as e:
        reset_pot_edit()
        empty_count = 0
        hall_stable_since = None
        # 다음 정상 샘플에서 눌린 버튼을 재동작시키지 않는다.
        previous_next = previous_confirm = True
        print(f"[센서 통신 대기] {e}", flush=True)
        time.sleep(0.2)
    except Exception as e:
        empty_count = 0
        previous_next = previous_confirm = True
        print(f"[시스템 오류] {e}", flush=True)
        traceback.print_exc()
        append_log("fail", "", "system_error", str(e))
        time.sleep(0.2)

# ==================== 프로그램 실행 ====================

init_csv()
print(f"[시작] 테스트 로그: {CSV_PATH} / {SCENARIO}", flush=True)

print("================================", flush=True)
print("     먼저 먹어요 시스템 실행", flush=True)
print("================================", flush=True)

print("소비기한 설정: 0~30일", flush=True)
print(f"ToF 감지 기준: {FOOD_THRESHOLD_MM}mm / 제거 확인: {EMPTY_CONFIRM_COUNT}회", flush=True)
print("ToF 연속 측정 모드: ON", flush=True)
print("ToF 자동 초기화 재시도: ON", flush=True)
print("트레이 보관 공간: 4칸", flush=True)
print("다음 버튼: 90도 자동 회전", flush=True)
print("문 닫힘: 소비기한 자동 배치", flush=True)
print("홀센서 흔들림 보정: ON", flush=True)
print("가변저항 미조작 시간: 3초", flush=True)
print("평상시 등록 소비기한 표시: ON", flush=True)
print("가변저항 안정화: 중앙값 5회 / 조작 기준 24 / 날짜 경계 보정", flush=True)


App.run(user_loop=loop)

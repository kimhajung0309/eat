import argparse
import csv
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

SCENARIOS = {
    'normal': '정상 동작',
    'boundary': '경계·이상 상황',
    'endurance': '장시간 동작',
}
MODES = {
    'manual': '수동 90도 회전',
    'auto': '자동 배치 전체 (실제 이동 시도)',
    'auto_step': '자동 배치 중 한 칸 회전',
    'already_front': '이미 앞쪽에 있는 식품',
    'sensor_read': '센서 측정',
}
ERRORS = {
    'bridge_attempt': 'Bridge 호출 실패 기록 (재시도 포함)',
    'hall_lost': '홀센서 감지 상실 기록',
    'mcu_reset_suspected': 'MCU 재부팅 의심 기록 (확정 아님)',
    'system_error': '시스템 오류 기록',
}


def valid_ms(row):
    try:
        value = float(row['ms'])
        return value if math.isfinite(value) and value >= 0 else None
    except (ValueError, TypeError):
        return None


def report_group(rows, mode):
    ok = [r for r in rows if r['status'] == 'ok']
    fail = [r for r in rows if r['status'] == 'fail']
    total = len(rows)
    times = [v for r in ok if (v := valid_ms(r)) is not None]
    fail_times = [v for r in fail if (v := valid_ms(r)) is not None]
    print(f'\n[{MODES.get(mode, mode)}]')
    if not total:
        print('측정 기록 없음')
        return
    print(f'전체: {total}회 / 성공: {len(ok)}회 / 실패: {len(fail)}회')
    print(f'성공률: {len(ok)/total*100:.2f}%')
    print(f'로그 기준 실패율: {len(fail)/total*100:.2f}%')
    if times:
        print(f'평균 응답 시간(성공): {mean(times)/1000:.3f}초')
        print(f'최대 응답 시간(성공): {max(times)/1000:.3f}초')
        print(f'응답 시간 측정 건수: {len(times)}/{len(ok)}회')
    else:
        print('성공 동작의 응답 시간 기록 없음')
    if fail_times:
        print(f'실패 동작 최대 소요 시간: {max(fail_times)/1000:.3f}초')
    for reason, count in Counter(r['detail'] or '미기록' for r in fail).most_common():
        print(f'실패 원인: {reason} ({count}회)')


def summarize(path, scenario=None, mode=None):
    with path.open(encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        required = {'time', 'status', 'ms', 'scenario', 'mode', 'detail'}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError('현재 fridge_test.csv의 6개 열이 필요합니다: time,status,ms,scenario,mode,detail')
        rows = list(reader)
    valid = [r for r in rows if all(r.get(k) is not None for k in required)
             and r['status'] in ('ok', 'fail')]
    if len(valid) != len(rows):
        print(f'불완전하거나 상태가 잘못된 행 {len(rows)-len(valid)}개 제외')
    grouped = defaultdict(list)
    for row in valid:
        if scenario and row['scenario'] != scenario:
            continue
        if mode and row['mode'] != mode:
            continue
        grouped[row['scenario']].append(row)
    print(f'분석 파일: {path}')
    if not grouped:
        print('선택한 조건의 측정 기록이 없습니다.')
        return
    order = list(SCENARIOS) + sorted(set(grouped) - set(SCENARIOS))
    for key in order:
        if key not in grouped:
            continue
        group = grouped[key]
        print('\n' + '=' * 48)
        print(f'{SCENARIOS.get(key, key)} ({key})')
        print(f'기록 구간: {group[0]["time"]} ~ {group[-1]["time"]}')
        for name in ([mode] if mode else MODES):
            if name in ERRORS:
                continue
            report_group([r for r in group if r['mode'] == name], name)
        if not mode or mode in ERRORS:
            print('\n[오류 기록]')
            for name, title in ERRORS.items():
                if not mode or name == mode:
                    print(f'{title}: {sum(r["mode"] == name for r in group)}회')
        if not mode:
            unknown = Counter(r['mode'] for r in group if r['mode'] not in MODES and r['mode'] not in ERRORS)
            for name, count in unknown.items():
                print(f'기타 기록 {name}: {count}회')
    print('\n주의: 각 동작과 시나리오는 합산하지 않습니다.')
    print('로그 성공 여부는 코드 판정입니다. 실제 위치·각도 오차·탈조·멈춤·재부팅은 직접 확인하세요.')
    print('자동 배치 시간은 rotate_to 호출부터 완료까지이며 문 닫힘 후 대기 시간은 포함하지 않습니다.')
    print('Bridge 실패 기록과 센서 실패 기록은 중복될 수 있습니다.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='회전 트레이 테스트 로그 분석')
    parser.add_argument('csv_path', nargs='?', type=Path,
                        default=Path(__file__).resolve().with_name('fridge_test.csv'))
    parser.add_argument('--scenario', choices=list(SCENARIOS))
    parser.add_argument('--mode', choices=list(MODES) + list(ERRORS))
    args = parser.parse_args()
    try:
        summarize(args.csv_path, args.scenario, args.mode)
    except (OSError, ValueError, csv.Error) as e:
        parser.exit(1, f'분석 실패: {e}\n')

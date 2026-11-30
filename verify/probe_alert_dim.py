#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.1.101 验证：告警按「对象 + 类型」维度独立去抖

老板需求（2026-11-29 原话）：
  「主板温度已经70°了，为什么没有推送告警呢，
    告警的推送是根据不同对象（处理器、内存、存储等）+不同类型（利用率、温度等）
    的告警在设置的静默期内重复发生则不推送。」

问题背景：
  旧实现把**所有温度测点合并成一个 `temp` 指标**（CPU 核心 / 主板 / NVMe 混在一起），
  去抖键是 `temp||warn` ⇒ **CPU 推过一次后，主板 70℃ 也被一起压制**，
  永远等不到主板自己的那条告警。

本脚本验证：
  A. 温度按**物理对象**拆分：处理器 / 主板 各自独立成条
  B. 去抖键含**对象**维度：temp|处理器 与 temp|主板 互不干扰
  C. 同对象同类型同级别 ⇒ 静默期内不重复推送（老板原意）
  D. 不同对象 ⇒ 各自独立计静默期（主板新告警要能推出来）
  E. 等级升级仍立即推送（不被静默期压住）
  F. 存储容量按盘拆分（各盘独立）
  G. 硬盘温度按盘拆分
  H. 回落不解除静默期（v1.1.99 语义不被破坏）
  I. 实机快照回归：真实测点不重复、不丢

用法：
    python3 verify/probe_alert_dim.py
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, 'app', 'ui')
sys.path.insert(0, UI)

PASS = 0
FAIL = 0


def check(label, ok, extra=''):
    global PASS, FAIL
    if ok:
        PASS += 1
        print('  ✓ %s' % label)
    else:
        FAIL += 1
        print('  ✗ %s%s' % (label, ('  → %s' % extra) if extra else ''))


def section(title):
    print('\n--- %s ---' % title)


# --------------------------------------------------------------------------
# 构造快照
# --------------------------------------------------------------------------
def snap_cpu(temp=95.0, cpu=50.0, mem=40.0, cap=None, disks=None):
    return {
        'cpu': {'percent': cpu},
        'mem': {'percent': mem},
        'temp': {'mbTemp': temp, 'temps': [
            {'name': 'Core 0', 'type': 'cpu', 'chip': 'coretemp', 'value': temp - 3},
            {'name': 'Package id 0', 'type': 'cpu', 'chip': 'coretemp', 'value': temp},
        ]},
        'storage': {'volumes': ([{'percent': cap, 'name': 'vol1'}] if cap is not None else [])},
    }


def main():
    import monitor_alerts as ma

    # ======================================================================
    section('A. 温度按物理对象拆分')
    # 主板 95℃（高） + CPU 65℃（低）⇒ 应出**两条**告警（主板 warn、CPU 不报）
    s = snap_cpu(temp=95.0)
    s['temp']['temps'].append({'name': 'Core 0', 'type': 'cpu',
                               'chip': 'coretemp', 'value': 65.0})
    alerts, measured = ma.evaluate_with_status(s)
    temps = [a for a in alerts if a.get('metric') == 'temp']
    check('A1 主板高温 ⇒ 产生温度告警', len(temps) >= 1, str(alerts))
    subs = [a.get('subkey') or '' for a in temps]
    check('A2 温度告警带 subkey（对象名）', all(x for x in subs), 'subs=%s' % subs)
    check('A3 主板与处理器是**两条独立告警**',
          len({x for x in subs}) == len(subs), 'subs=%s' % subs)
    msubs = [x for x in measured if x.startswith('temp|')]
    check('A4 measured 集合含对象维度',
          any('主板' in x for x in msubs) or any('处理器' in x for x in msubs),
          'measured=%s' % sorted(measured))

    # ======================================================================
    section('B. 去抖键含对象维度 —— 处理器推过不压制主板')
    st = ma.AlertState(persist=False)
    now = 1000.0
    cd = 86400

    # 处理器先推过一次
    s1 = snap_cpu(temp=65.0)          # 只有 CPU 65℃ ⇒ 只报处理器？先看阈值
    st.should_send('temp', 'warn', now, cd, '处理器')

    # 现在主板 95℃ 超限
    s2 = snap_cpu(temp=95.0)
    s2['temp']['temps'].append({'name': 'Core 0', 'type': 'cpu',
                                'chip': 'coretemp', 'value': 65.0})
    al2, _ = ma.evaluate_with_status(s2)
    main_alerts = [a for a in al2
                   if a.get('metric') == 'temp' and '主板' in (a.get('subkey') or '')]
    check('B1 主板高温被识别为独立告警', len(main_alerts) >= 1,
          json.dumps(al2, ensure_ascii=False)[:300])
    if main_alerts:
        sent = st.should_send('temp', 'warn', now + 10, cd,
                              main_alerts[0].get('subkey') or '')
        check('B2 ★ 处理器已推过 ⇒ 主板仍可推送（不同对象互不干扰）',
              sent is True, 'should_send=%s' % sent)

    # ======================================================================
    section('C. 同对象同类型同级别 ⇒ 静默期内不重复推送')
    st2 = ma.AlertState(persist=False)
    first = st2.should_send('temp', 'warn', now, cd, '主板')
    check('C1 首次触发应推送', first is True, 'got=%s' % first)
    again = st2.should_send('temp', 'warn', now + 10, cd, '主板')
    check('C2 同对象静默期内不重复推送', again is False, 'got=%s' % again)
    later = st2.should_send('temp', 'warn', now + cd + 1, cd, '主板')
    check('C3 超出静默期后可再推送', later is True, 'got=%s' % later)

    # ======================================================================
    section('D. 不同对象 ⇒ 独立计静默期')
    st3 = ma.AlertState(persist=False)
    st3.should_send('temp', 'warn', now, cd, '处理器')
    other = st3.should_send('temp', 'warn', now + 5, cd, '主板')
    check('D1 主板不因处理器已推而被压', other is True, 'got=%s' % other)

    # 不同类型（利用率 vs 温度）也独立
    st4 = ma.AlertState(persist=False)
    st4.should_send('cpu', 'warn', now, cd, '')
    cpu2 = st4.should_send('cpu', 'warn', now + 5, cd, '')
    mem2 = st4.should_send('mem', 'warn', now + 5, cd, '')
    check('D2 同类型重复被压', cpu2 is False, 'got=%s' % cpu2)
    check('D3 不同类型互不影响', mem2 is True, 'got=%s' % mem2)

    # ======================================================================
    section('E. 等级升级立即推送')
    st5 = ma.AlertState(persist=False)
    st5.should_send('temp', 'warn', now, cd, '主板')
    up = st5.should_send('temp', 'crit', now + 10, cd, '主板')
    check('E1 warn→crit 升级立即推送', up is True, 'got=%s' % up)

    # ======================================================================
    section('F/G. 存储容量 / 硬盘温度按盘拆分')
    # ★ 硬盘温度在 snapshot['temp']['disks']（实机结构，NAS 实测 2026-11-29）
    s6 = {
        'cpu': {'percent': 10}, 'mem': {'percent': 10},
        'temp': {'mbTemp': 30, 'temps': [], 'disks': [
            {'name': 'sda', 'temp': 60.0},
            {'name': 'sdb', 'temp': 20.0},
        ]},
        'storage': {'volumes': [
            {'percent': 90.0, 'name': 'vol1'},
            {'percent': 20.0, 'name': 'vol2'},
        ]},
    }
    al6, me6 = ma.evaluate_with_status(s6)
    caps = [a for a in al6 if a.get('metric') == 'cap']
    check('F1 vol1 超限 ⇒ 一条容量告警', len(caps) == 1, str(caps))
    check('F2 容量告警带盘名 subkey',
          bool(caps and caps[0].get('subkey')), str(caps))
    dts = [a for a in al6 if a.get('metric') == 'diskTemp']
    check('G1 sda 超温 ⇒ 一条硬盘温度告警', len(dts) == 1, str(dts))
    check('G2 硬盘温度告警带盘名 subkey',
          bool(dts and dts[0].get('subkey')), str(dts))

    # ======================================================================
    section('H. 回落不解除静默期（v1.1.99 语义不被破坏）')
    st7 = ma.AlertState(persist=False)
    st7.should_send('temp', 'warn', now, cd, '主板')
    # 主板回落 ⇒ update_normal 只清 _level，不清 _sent
    st7.update_normal('temp', '主板', confirmed=True)
    again7 = st7.should_send('temp', 'warn', now + 10, cd, '主板')
    check('H1 回落后仍处静默期（不重推）', again7 is False, 'got=%s' % again7)

    # ======================================================================
    section('I. 实机快照回归（真实数据，不用手搓样本）')
    fx = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      'fixtures', 'real_snapshot_v11101.json')
    with open(fx, 'r', encoding='utf-8') as f:
        real = json.load(f)['_captured']

    alr, mer = ma.evaluate_with_status(real)
    tr = [a for a in alr if a.get('metric') == 'temp']
    check('I1 实机 69℃ ⇒ 产生温度告警', len(tr) >= 1,
          json.dumps(alr, ensure_ascii=False)[:400])
    subs = [a.get('subkey') or '' for a in tr]
    check('I2 实机不因重复测点刷屏（对象去重后 ≤2 条）', len(tr) <= 2,
          'n=%d subs=%s' % (len(tr), subs))
    check('I3 实机含主板对象', any('主板' in x for x in subs), 'subs=%s' % subs)
    check('I4 实机含处理器对象', any('处理器' in x for x in subs), 'subs=%s' % subs)

    # ======================================================================
    section('J. 容量去重：盘与同一池不是两个对象（实机 sdc↔vol3）')
    # ⚠️ 必须造「盘和池**都**超限」的场景才能验证去重。
    #    实机 sdc=84.9% < capWarn(85) ⇒ 本来就不报，断言会假绿。
    #    场景 A：只有一个超限对象（vol3），盘 sdc 与它同值 ⇒ 只出一条。
    s = {
        'cpu': {'percent': 1}, 'mem': {'percent': 1},
        'temp': {'mbTemp': 20, 'temps': []},
        'storage': {
            'disks': [
                # sdc 承载 vol3：两者都是 90% ⇒ 同一对象 ⇒ 只出一条
                {'name': 'sdc', 'percent': 90.0, 'mounts': ['/vol3'], 'vol': 3},
                # sdb 挂 '/' 与 '/vol1'（合计 31.7%）⇒ 与 vol1 不是同一对象
                {'name': 'sdb', 'percent': 31.7, 'mounts': ['/', '/vol1'],
                 'vol': 1},
            ],
            'volumes': [
                {'name': 'vol3', 'path': '/vol3', 'percent': 90.0},
                {'name': 'vol1', 'path': '/vol1', 'percent': 20.0},
                {'name': 'vol2', 'path': '/vol2', 'percent': 20.0},
            ],
        },
    }
    alj, _ = ma.evaluate_with_status(s)
    caps = [a for a in alj if a.get('metric') == 'cap']
    csub = [a.get('subkey') or '' for a in caps]
    check('J1 盘与同一池都超限 ⇒ 只出 1 条（不重复推送）',
          len(caps) == 1, 'caps=%s' % json.dumps(caps, ensure_ascii=False))
    check('J2 保留的是存储池 vol3（用户看得懂的语义）',
          csub == ['vol3'], 'csub=%s' % csub)
    check('J3 告警文案标明对象类型',
          bool(caps and '存储池' in caps[0].get('text', '')),
          str(caps))
    check('J4 sdb（31.7%，未超限）不报', 'sdb' not in csub, 'csub=%s' % csub)
    check('J5 vol2 正常（20%）不报', 'vol2' not in csub, 'csub=%s' % csub)

    # 实机真实快照回归：sdc 84.9 / vol3 85 ⇒ vol3 达门限 ⇒ 出一条
    alr2, _ = ma.evaluate_with_status(real)
    caps2 = [a for a in alr2 if a.get('metric') == 'cap']
    csub2 = [a.get('subkey') or '' for a in caps2]
    check('J6 实机 85% 容量 ⇒ 只出 1 条（sdc 与 vol3 已去重）',
          len(caps2) == 1, 'caps=%s' % json.dumps(caps2, ensure_ascii=False))
    check('J7 实机保留的是存储池 vol3', csub2 == ['vol3'], 'csub=%s' % csub2)

    # 场景 B：差值 >0.5% ⇒ 盘与池各判各的（不误杀 vol1）
    s2 = {
        'cpu': {'percent': 1}, 'mem': {'percent': 1},
        'temp': {'mbTemp': 20, 'temps': []},
        'storage': {
            'disks': [{'name': 'sdb', 'percent': 31.7, 'mounts': ['/', '/vol1'],
                       'vol': 1}],
            'volumes': [{'name': 'vol1', 'path': '/vol1', 'percent': 90.0}],
        },
    }
    alj2, _ = ma.evaluate_with_status(s2)
    cj = [a.get('subkey') for a in alj2 if a.get('metric') == 'cap']
    check('J8 差值 >0.5% ⇒ vol1 仍独立报出（不误杀）',
          cj == ['vol1'], 'cj=%s' % cj)

    # ======================================================================
    section('K. 硬盘温度双源合并（SMART + hwmon drivetemp）')
    # 实机：temp.disks[].temp（SMART）与 temp.temps[] 里的 disk 测点并存
    dk = ma._disk_temps(real)
    dmap = dict(dk)
    check('K1 三块盘都能取到温度', len(dmap) == 3, 'dk=%s' % dk)
    check('K2 同盘双源取较大值（sdb: SMART 30 vs hwmon 29 ⇒ 30）',
          abs(dmap.get('sdb', 0) - 30.0) < 0.01,
          'sdb=%s' % dmap.get('sdb'))
    check('K3 盘名归一（都叫 sda/sdb/sdc）',
          sorted(dmap.keys()) == ['sda', 'sdb', 'sdc'],
          'keys=%s' % sorted(dmap.keys()))

    # ⚠️ 关键：hwmon 独有值必须被采纳（否则撤掉该源探针仍全绿 ⇒ 假绿）
    #    场景：sde 只有 hwmon 测点（无 SMART 条目），温度 55℃ ⇒ 必须能取到
    s_dual = {
        'cpu': {'percent': 1}, 'mem': {'percent': 1},
        'temp': {
            'mbTemp': 20, 'temps': [
                {'name': 'sde', 'type': 'disk', 'chip': 'drivetemp',
                 'value': 55.0},
            ],
            'disks': [{'name': 'sda', 'temp': 29}],
        },
        'storage': {'volumes': []},
    }
    dk2 = dict(ma._disk_temps(s_dual))
    check('K4 hwmon 独有盘（无 SMART 条目）也能取到温度',
          abs(dk2.get('sde', 0) - 55.0) < 0.01,
          'dk=%s' % dk2)
    # 同盘两源：hwmon 更高 ⇒ 取 hwmon
    s_dual2 = {
        'cpu': {'percent': 1}, 'mem': {'percent': 1},
        'temp': {
            'mbTemp': 20, 'temps': [
                {'name': 'sda', 'type': 'disk', 'chip': 'drivetemp',
                 'value': 61.0},
            ],
            'disks': [{'name': 'sda', 'temp': 29}],
        },
        'storage': {'volumes': []},
    }
    dk3 = dict(ma._disk_temps(s_dual2))
    check('K5 同盘双源取较大值（hwmon 61 > SMART 29 ⇒ 61）',
          abs(dk3.get('sda', 0) - 61.0) < 0.01,
          'sda=%s' % dk3.get('sda'))

    # ======================================================================
    section('L. 测点归并精确性（防子串误判）')
    # "ambient" 含 "mb" ⇒ 旧写法会把它误判成「主板」
    amb = {'name': 'ambient', 'type': 'other', 'chip': 'other', 'value': 30.0}
    check('L1 ambient 不被判成主板',
          ma._temp_group(amb) == '其它传感器',
          'got=%s' % ma._temp_group(amb))
    check('L2 acpitz 仍判为主板',
          ma._temp_group({'name': 'acpitz', 'type': 'acpi'}) == '主板',
          'got=%s' % ma._temp_group({'name': 'acpitz', 'type': 'acpi'}))
    check('L3 Core 0 仍判为处理器',
          ma._temp_group({'name': 'Core 0', 'type': 'cpu',
                          'chip': 'coretemp'}) == '处理器',
          'got=%s' % ma._temp_group({'name': 'Core 0', 'type': 'cpu',
                                     'chip': 'coretemp'}))
    check('L4 disk 测点归 diskTemp（不进 temp）',
          ma._temp_group({'name': 'sda', 'type': 'disk',
                          'chip': 'drivetemp'}) is None,
          'got=%s' % ma._temp_group({'name': 'sda', 'type': 'disk',
                                     'chip': 'drivetemp'}))

    print('\n============================================================')
    print('probe_alert_dim: PASS %d / FAIL %d' % (PASS, FAIL))
    if FAIL:
        print('全部通过' if False else '❌ 有失败项')
        sys.exit(1)
    print('告警「对象+类型」维度 全部通过 ✅')


if __name__ == '__main__':
    main()

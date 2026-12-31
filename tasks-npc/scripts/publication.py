"""Public projection. No raw evidence, profiles, paths or private text are mirrored."""

from contextlib import closing
import json
import re


STATUS = {"issued": "未开始", "in_progress": "进行中", "submitted": "待验收",
          "needs_revision": "需修改", "conditional": "有条件通过", "passed": "已通过",
          "paused": "已暂停", "cancelled": "已取消"}
RESULT = {"met": "满足", "minor_gap": "小缺口", "not_met": "待修改", "unknown": "待澄清"}
VERDICT = {"passed": "通过", "conditional": "有条件通过", "failed": "需修改", "unverifiable": "无法验收"}
PRIVATE = re.compile(
    r"(?i)(?:(?<!\w)[a-z]:[\\/]|/users/|/home/|file://|\\\\[^\s\\]+\\|\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"[\w.+-]+@[\w.-]+\.\w+|(?:github_pat_|gh[pousr]_|sk-)[\w-]{10,}|-----BEGIN .*PRIVATE KEY|"
    r"https?://[^\s/]+@|\b(?:password|authorization|token|api[_-]?key)\s*[:=]|\b1[3-9]\d{9}\b)"
)


def field(record, name, limit=160):
    value = record["data"].get("public", {}).get(name, "")
    if not isinstance(value, str) or len(value) > limit or PRIVATE.search(value) or '\x00' in value:
        raise ValueError("unsafe_public_field:" + record['kind'] + '.' + name)
    return value.strip().replace('\r\n', '\n')


def slug(record):
    key = record['id']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', key) or PRIVATE.search(key):
        raise ValueError('invalid_public_id')
    return key


def study_date(item):
    day = item['data'].get('period', '')
    return day if isinstance(day, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else item['updated_at'][:10]


def collect(ledger):
    with closing(ledger.connect()) as db:
        db.execute('BEGIN')
        objects = ledger._objects(db)
        revision = db.execute('SELECT MAX(sequence) FROM events').fetchone()[0]
    records = sorted(objects.values(), key=lambda r: (r['updated_at'], r['id']), reverse=True)
    tasks = [r for r in records if r['kind'] == 'task']
    active = next((r for r in tasks if r['data']['status'] not in ('passed','cancelled','paused')), None)
    baseline = objects.get(('assessment', 'BASELINE-001'), {}).get('data', {})
    skills = [r for r in records if r['kind'] == 'ability' and r['data']['level']]
    reflections = sorted((r for r in records if r['kind'] == 'reflection' and field(r, 'body', 16000)),
                         key=study_date, reverse=True)
    cues = []
    for r in records:
        if r['kind'] in {'reflection','review','ability','task'}:
            cue = field(r, 'focus', 100)
            if cue and cue not in cues:
                cues.append(cue)
    context = {
        'schema': 1, 'revision': revision, 'updated': records[0]['updated_at'][:10],
        'baseline': {'status': baseline.get('status'), 'answered': len(baseline.get('answered', {}))},
        'tasks': len(tasks), 'passed': sum(t['data']['status'] == 'passed' for t in tasks),
        'active': {'id': slug(active), 'status': active['data']['status']} if active else None,
        'focus': cues[:3],
        'skills': [{'name': field(r, 'title', 48) or r['data']['domain'],
                    'level': r['data']['level'], 'confidence': r['data']['confidence']}
                   for r in skills[:10]],
    }
    for r in reflections:
        if type(r['data'].get('score')) is int and 0 <= r['data']['score'] <= 100:
            context['last_score'] = {'date': study_date(r), 'score': r['data']['score']}
            break
    return context, records, tasks, reflections


def render(bundle):
    ctx, records, tasks, reflections = bundle
    files = {'learning/context.json': json.dumps(ctx, ensure_ascii=False, indent=2) + '\n'}
    home = ['# Tasks-NPC 学习进度', '', f"更新：{ctx['updated']} · 共 {len(tasks)} 项任务，已通过 {ctx['passed']} 项。",
            '', '## 下一步', '', *['- ' + cue for cue in ctx['focus']], '', '## 任务与反馈', '']
    grouped = {}
    for r in records:
        if r['kind'] in ('review', 'resource', 'evidence'):
            grouped.setdefault(r['data'].get('task_id'), []).append(r)
    for task in tasks:
        key, data = slug(task), task['data']
        title = field(task, 'title') or '学习任务'
        folder = 'tasks/' + key
        status = STATUS[data['status']]
        home.append(f"- [{key} · {title}]({folder}/task.md) · {status} · [反馈]({folder}/feedback.md)")
        card = ['# ' + title, '', f"{key} · 梯度 {data['gradient']} · 预计 {data['budget_minutes']} 分钟 · {status}",
                '', '[查看反馈](feedback.md)', '', field(task, 'body', 32000)]
        feedback = ['# ' + key + ' 验收反馈', '', '[返回任务](task.md)', '', '当前状态：' + status]
        linked = grouped.get(key, [])
        feedback.extend(['', f"已记录 {sum(r['kind'] == 'evidence' for r in linked)} 份作答、补充或澄清。"])
        for r in linked:
            d = r['data']
            if r['kind'] == 'review':
                label = '当前验收' if r['id'] == data.get('review_id') else '历史验收'
                feedback.extend(['', f"## {label} · {r['updated_at'][:10]} · {VERDICT[d['verdict']]}", '',
                                 ' / '.join(f"第{i}项：{RESULT[c['result']]}" for i,c in enumerate(d['checks'],1)),
                                 '', field(r, 'body', 16000)])
            elif r['kind'] == 'resource' and field(r, 'body', 32000):
                target = feedback if r['id'] in data.get('feedback_resource_ids', []) else card
                target.extend(['', '## ' + (field(r, 'title') or '学习材料'), '', field(r, 'body', 32000)])
        feedback.extend(['', field(task, 'feedback', 16000)])
        files['learning/' + folder + '/task.md'] = '\n'.join(card).strip() + '\n'
        files['learning/' + folder + '/feedback.md'] = '\n'.join(feedback).strip() + '\n'
    home.extend(['', '## 复盘', ''])
    for r in reflections:
        path = 'reflections/' + slug(r) + '.md'
        title = field(r, 'title') or '学习复盘'
        home.append(f"- {study_date(r)} · [{title}]({path})")
        files['learning/' + path] = f"# {title}\n\n{field(r, 'body', 16000)}\n"
    home.extend(['', '## 能力观察', '', '摸底已答 ' + str(ctx['baseline']['answered']) + ' 题。以下仅为细分能力，暂定不等于已验证。', ''])
    for item in ctx['skills']:
        home.append(f"- {item['name']}：{item['level']}（{item['confidence']}）")
    files['learning/progress.md'] = '\n'.join(home) + '\n'
    if len(set(p.casefold() for p in files)) != len(files) or any(PRIVATE.search(s) for s in files.values()):
        raise ValueError('unsafe_public_export')
    return files

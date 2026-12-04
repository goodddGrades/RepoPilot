"""从 docs/contracts/database-schema.json 生成/校验 DDL。

字典是字段唯一来源，DDL 不允许手工维护第二份。生成规则：
- 表默认 utf8mb4/utf8mb4_bin；CHAR(26) 一律 ascii/ascii_bin（ULID）；
- 每条 CHECK 生成具名约束，便于集成测试断言具体失败原因。

**V2 Step 4 起这个工具不再改写历史迁移**（原来那套 sha256 冻结门禁已解除）：
    冻结机制要求仓库把"已发布迁移的哈希"当门禁守着，改字典就得走一圈额外流程，
    而它实际防的是"有人手改历史迁移"。真正的守卫在别处——Flyway 自己的 checksum
    会让改过的迁移在已有环境上直接失败，`SchemaDictionaryIT` 则用真实库校验最终状态。
    两层加起来足够，再加一层 hash 冻结只是给正常开发添摩擦。

    现在这个工具的职责收敛为两件事：

    1. `--check`（CI 用）：校验**字典自身**是否合法、是否覆盖了所有迁移分组。
       它不比对磁盘上的迁移文件——那些是历史，比对它们只会逼人改历史。
    2. `--stdout`：把字典对应的完整 DDL 打到标准输出，供审计或从零建库参考。

    **物理外键不再生成**（`EMIT_PHYSICAL_FOREIGN_KEYS = False`）：
    字典里的 `foreign_keys` 仍然是唯一来源，但它的语义变成了
    「逻辑关联声明」——用来校验列类型是否与父表一致、用来要求关联列上必须有前缀索引。
    V8 迁移已经把 V1~V7 建立的 47 条物理外键全部删掉，
    引用完整性改由应用层在写入入口显式校验（见 `EvaluationBatchService` 等）。

用法：
    python tools/gen_ddl_from_dict.py --check     # 只校验字典，CI 用
    python tools/gen_ddl_from_dict.py --stdout    # 打印完整 DDL（不含物理外键）
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DICT_PATH = ROOT / 'docs/contracts/database-schema.json'

# 是否把字典里的 foreign_keys 落成物理外键。V2 Step 4 起为 False。
EMIT_PHYSICAL_FOREIGN_KEYS = False

# 按字典顺序切分迁移；每组开头注释说明这组表为什么放在一起。
#
# 这张表仍然有用：它保证"字典里新增了表却忘了想清楚该放哪个迁移"会立刻报错。
# 注意 V6 的名字带 Inbox，是因为它建表时确实建了 inbox_events——
# V1~V7 是历史，不改文件名（改了 Flyway 会当成新迁移重跑）。
GROUPS = [
    ('V2__identity_and_configuration.sql', '身份、数据集与评测方案配置', [
        'agents', 'agent_versions', 'datasets', 'dataset_versions', 'dataset_cases',
        'evaluator_definitions', 'evaluation_plans', 'evaluation_plan_versions',
        'evaluation_plan_items',
    ]),
    ('V3__experiment_and_execution.sql', '实验、执行记录、产物与轨迹', [
        'experiments', 'experiment_targets', 'evaluation_runs', 'run_attempts',
        'artifacts', 'trace_events',
    ]),
    ('V4__evaluation_batch_and_result.sql', '评测批次、批次 Run 登记、Job 与结果', [
        'evaluation_batches', 'evaluation_batch_runs', 'evaluation_jobs',
        'evaluation_job_attempts', 'evaluation_results',
    ]),
    ('V5__annotation_and_import.sql', '人工标注与导入记账', [
        'annotation_tasks', 'annotation_records', 'import_batches', 'import_records',
        'import_errors',
    ]),
    # inbox_events 已于 V8 删除，不再属于任何迁移分组
    ('V6__reliability_helpers.sql', '可靠性辅助表（Outbox/幂等）', [
        'outbox_events', 'api_idempotency_keys',
    ]),
]

NUMERIC_DEFAULT = re.compile(r'^-?\d+(\.\d+)?$')
FUNCTION_DEFAULT = re.compile(r'^[A-Z_]+\(.*\)$')
ID_TYPE = 'CHAR(26)'
ID_ATTRS = 'CHARACTER SET ascii COLLATE ascii_bin'


def q(name: str) -> str:
    return '`' + name + '`'


def esc(text: str) -> str:
    return text.replace('\\', '\\\\').replace("'", "''")


def column_sql(col: dict) -> str:
    name, ctype = col['name'], col['type']
    attrs = ' ' + ID_ATTRS if ctype == ID_TYPE else ''
    if col.get('generated_expression'):
        base = f'{q(name)} {ctype}{attrs} GENERATED ALWAYS AS ({col["generated_expression"]})'
        return base + (' STORED' if col.get('generated_stored') else ' VIRTUAL')
    base = f'{q(name)} {ctype}{attrs}'
    base += '' if col['nullable'] else ' NOT NULL'
    default = col.get('default')
    if default is not None:
        if ctype == 'BOOLEAN' and default in ('true', 'false'):
            # 字典写 JSON 语义的 true/false；MySQL 的 BOOLEAN 是 TINYINT(1)，
            # 直接给字符串 'true' 会被判为非法默认值
            base += ' DEFAULT ' + default.upper()
        elif NUMERIC_DEFAULT.match(default) or FUNCTION_DEFAULT.match(default):
            base += f' DEFAULT {default}'
        else:
            base += f" DEFAULT '{esc(default)}'"
    return base


def name_for(prefix: str, table: str, cols: list[str], width: int = 64) -> str:
    raw = f'{prefix}_{table}_' + '_'.join(cols)
    raw = re.sub(r'[^a-z0-9_]', '', raw.lower())
    if len(raw) <= width:
        return raw
    # 截断后加稳定后缀，避免两个长名字撞车；不用内置 hash()，它随进程加盐
    digest = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:6]
    return raw[:width - 7].rstrip('_') + '_' + digest


def table_sql(name: str, t: dict) -> str:
    lines: list[str] = []
    lines.append(f'CREATE TABLE {q(name)} (')
    body: list[str] = []
    for col in t['columns']:
        body.append('  ' + column_sql(col))
    body.append('  PRIMARY KEY (' + ', '.join(q(c) for c in t['primary_key']) + ')')
    for cols in t['unique_keys']:
        body.append(f'  UNIQUE KEY {q(name_for("uk", name, cols))} (' + ', '.join(q(c) for c in cols) + ')')
    for cols in t['indexes']:
        body.append(f'  KEY {q(name_for("idx", name, cols))} (' + ', '.join(q(c) for c in cols) + ')')
    for i, expr in enumerate(t['checks'], start=1):
        body.append(f'  CONSTRAINT {q(f"ck_{name}_{i}")} CHECK ({expr})')
    if EMIT_PHYSICAL_FOREIGN_KEYS:
        for fk in t['foreign_keys']:
            body.append(fk_clause(name, fk))
    lines.append(',\n'.join(body))
    lines.append(f") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='{esc(t['description'])}';")
    for fk in t.get('foreign_keys', []):
        lines.append('-- 逻辑关联（不建物理外键，应用层校验）: '
                     + ', '.join(q(c) for c in fk['columns'])
                     + ' -> ' + q(fk['references_table'])
                     + '(' + ', '.join(q(c) for c in fk['references_columns']) + ')')
    return '\n'.join(lines)


def fk_clause(table: str, fk: dict) -> str:
    cols = fk['columns']
    ref = fk['references_columns']
    return ('  CONSTRAINT ' + q(name_for('fk', table, cols))
            + ' FOREIGN KEY (' + ', '.join(q(c) for c in cols) + ')'
            + f' REFERENCES {q(fk["references_table"])} (' + ', '.join(q(c) for c in ref) + ')'
            + f' ON DELETE {fk["on_delete"]} ON UPDATE {fk["on_update"]}')


def validate(tables: dict) -> list[str]:
    problems: list[str] = []
    for name, t in tables.items():
        cols = {c['name']: c for c in t['columns']}
        for key in t['unique_keys'] + t['indexes']:
            for c in key:
                ctype = cols[c]['type']
                # 只有大对象与非标量类型不能直接进索引；字符列还要看键长
                if ctype.startswith(('TEXT', 'BLOB', 'JSON')):
                    problems.append(f'{name}: 索引列 {c} 类型 {ctype} 不能直接建索引')
                    continue
                m = re.match(r'^(?:VAR)?CHAR\((\d+)\)$', ctype)
                if m and int(m.group(1)) > 768:
                    problems.append(f'{name}: 索引列 {c} 长度 {ctype} 超过 utf8mb4 单列键长上限')
        for fk in t.get('foreign_keys', []):
            parent_name = fk['references_table']
            if parent_name not in tables:
                problems.append(f'{name}: 逻辑关联指向不存在的表 {parent_name}')
                continue
            parent = tables[parent_name]
            pcols = {c['name']: c for c in parent['columns']}
            for c, pc in zip(fk['columns'], fk['references_columns']):
                if cols[c]['type'] != pcols[pc]['type']:
                    problems.append(f'{name}.{c} 与 {parent_name}.{pc} 类型不一致')
            # 不建物理外键之后，这条索引就是关联查询的唯一性能保障，
            # 同时也决定了"父行被删时应用层反查子行"的代价。
            has_leading = any(
                len(key) >= len(fk['columns']) and key[:len(fk['columns'])] == fk['columns']
                for key in t['unique_keys'] + t['indexes'])
            if not has_leading:
                problems.append(f'{name}: 逻辑关联列 {fk["columns"]} 缺少前缀索引')
        for col in t['columns']:
            comment = col.get('description', '')
            if len(comment) > 1024:
                problems.append(f'{name}.{col["name"]} 注释超过 1024 字符')
    return problems


def load_tables() -> dict[str, dict]:
    data = json.loads(DICT_PATH.read_text(encoding='utf-8'))
    tables: dict[str, dict] = data['tables']
    problems = validate(tables)
    if problems:
        raise SystemExit('字典校验失败：\n  ' + '\n  '.join(problems))

    assigned = {name: fname for fname, _, names in GROUPS for name in names}
    missing = [n for n in tables if n not in assigned]
    if missing:
        raise SystemExit('字典中有表未分配迁移：' + ', '.join(missing))
    extra = [n for names in [g[2] for g in GROUPS] for n in names if n not in tables]
    if extra:
        raise SystemExit('迁移分配引用了字典中不存在的表：' + ', '.join(extra))
    if set(assigned) != set(tables):
        raise SystemExit('迁移分配与字典表集合不一致')
    return tables


def build(tables: dict[str, dict]) -> dict[str, str]:
    files: dict[str, str] = {}
    for file_name, title, names in GROUPS:
        chunks = [
            f'-- {file_name.split("__")[0]} {title}',
            '-- 由 tools/gen_ddl_from_dict.py 依据 docs/contracts/database-schema.json 生成，'
            '供审计与从零建库参考。',
            '-- 物理外键不生成：关联关系由应用层校验，字典里的 foreign_keys 只是声明。',
            '',
        ]
        for name in names:
            t = tables[name]
            chunks.append(f'-- {name}：{t["description"]}')
            chunks.append(table_sql(name, t))
            chunks.append('')
        files[file_name] = '\n'.join(chunks).rstrip() + '\n'
    return files


def main() -> int:
    tables = load_tables()

    if '--stdout' in sys.argv:
        for name, content in build(tables).items():
            print(f'-- ===== {name} =====')
            print(content)
        return 0

    # 默认与 --check 都不写文件。
    #
    # 这一条是 V2 Step 4 的关键变化：V1~V7 已经是历史，任何一次自动覆写
    # 都会改变 Flyway checksum，让已有环境升级直接失败。
    # 想看字典对应的 DDL 请显式加 --stdout。
    if '--check' not in sys.argv:
        print('校验通过。本工具不再写迁移文件（V1~V7 属历史，改写会破坏 Flyway checksum）。\n'
              '查看字典对应的完整 DDL：python tools/gen_ddl_from_dict.py --stdout')
        return 0

    total_fk = sum(len(t.get('foreign_keys', [])) for t in tables.values())
    print(f'OK：字典校验通过，{len(tables)} 张表 / {total_fk} 条逻辑关联；'
          f'物理外键生成={EMIT_PHYSICAL_FOREIGN_KEYS}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

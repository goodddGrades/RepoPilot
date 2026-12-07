"""验证设计字典、文档链接和JSON Schema样例；不运行应用或MySQL。"""
from pathlib import Path
from datetime import datetime
from copy import deepcopy
import json
import re
import subprocess
import sys
import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
checks = 0

def check(condition, message):
    global checks
    checks += 1
    if not condition:
        raise AssertionError(message)

def load(path):
    return json.loads((ROOT/path).read_text(encoding='utf-8'))

fmt = FormatChecker()

# 文档检查范围 = 进版本库的文档 + 未被忽略的新文档。
# 不用裸 rglob：仓库里存在被 .gitignore 忽略的目录（tmp/、.workbuddy/、
# RepoPilot-design-v1.0/ 等）与依赖目录，它们不属于设计文档范围。
# 早期版本靠目录名黑名单，漏一个就让本地项数高于 CI（实测 1294 vs 1251），
# 使"本地 PASS 项数"不可比；改为以 git 的忽略规则为准，黑名单只作回退。
SKIP_DIRS = {
    '.git', '.idea', '.vscode', 'node_modules', 'target', 'dist', 'build',
    '.venv', 'venv', '.tools-venv', '__pycache__', 'logs', 'tmp', '.workbuddy',
}


def iter_markdown():
    try:
        out = subprocess.run(
            ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', '*.md'],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout.decode('utf-8')
        names = [n for n in out.split('\0') if n]
    except (OSError, subprocess.CalledProcessError):
        # 非 git 环境（例如只解压了归档）退化为目录遍历
        names = [
            p.relative_to(ROOT).as_posix()
            for p in sorted(ROOT.rglob('*.md'))
            if not any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts)
        ]
    for name in sorted(names):
        path = ROOT / name
        if path.exists():
            yield path


@fmt.checks('date-time', raises=(ValueError, TypeError))
def date_time(value):
    if not isinstance(value, str):
        return True
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', value):
        return False
    return datetime.fromisoformat(value.replace('Z', '+00:00')).tzinfo is not None

# 关联表以业务键作复合主键：它没有独立生命周期，ULID 代理键只会多一份索引。
# 其余业务表一律 ULID 单列主键。
#
# V3 删掉 evaluation_batch_runs（批次表）之后，当前没有关联表了。
# 保留这个集合而不是删掉分支：将来再出现"只表达多对多关系"的表时，
# 需要在这里显式登记，而不是让 ULID 主键规则被静默绕过。
ASSOCIATION_PK: dict[str, list[str]] = {}

def main():
    global checks
    tables = load('docs/contracts/database-schema.json')['tables']
    check(len(tables)==23, 'table count')
    for name,t in tables.items():
        columns = {c['name']:c for c in t['columns']}
        check(len(columns)==len(t['columns']), 'duplicate column: '+name)
        check(len(t['primary_key'])==len(set(t['primary_key'])), 'primary key repeats column: '+name)
        if name in ASSOCIATION_PK:
            check(t['primary_key']==ASSOCIATION_PK[name], 'association primary key: '+name)
            check(all(not columns[c]['nullable'] for c in t['primary_key']), 'association pk nullable: '+name)
        else:
            check(t['primary_key']==['id'], 'primary key: '+name)
            check(columns['id']['type']=='CHAR(26)' and not columns['id']['nullable'], 'ULID: '+name)
        for key in t['unique_keys']+t['indexes']+[t['primary_key']]:
            check(all(c in columns for c in key), 'key column: '+name)
        # 同一列组合不得既是多条 UNIQUE 又重复声明为普通索引；与主键相同的前缀索引也视为冗余
        declared = [tuple(k) for k in t['unique_keys']+t['indexes']]
        check(len(declared)==len(set(declared)), 'duplicate key declaration: '+name)
        check(tuple(t['primary_key']) not in declared, 'index duplicates primary key: '+name)
        for fk in t['foreign_keys']:
            parent = tables[fk['references_table']]
            pcols = {c['name']:c for c in parent['columns']}
            check(len(fk['columns'])==len(fk['references_columns']), 'FK arity: '+name)
            check(fk['references_columns'] in parent['unique_keys']+[parent['primary_key']], 'FK unique: '+name)
            for c,pc in zip(fk['columns'],fk['references_columns']):
                check(c in columns and pc in pcols, 'FK columns: '+name)
                check(columns[c]['type']==pcols[pc]['type'], 'FK type: '+name)
                check(not pcols[pc]['nullable'], 'FK parent key nullable: '+name+'.'+pc)
            check(fk['on_delete']=='RESTRICT', 'FK deletion: '+name)
            # 每条外键必须有显式声明的左前缀索引，禁止依赖 InnoDB 隐式建索引
            check(any(k[:len(fk['columns'])]==fk['columns'] for k in [t['primary_key']]+t['unique_keys']+t['indexes']),
                  'FK prefix index missing: '+name+' '+str(fk['columns']))
            # 复合外键中任一列可空会让 MATCH SIMPLE 跳过整条校验，必须显式登记为可选关系
            if len(fk['columns'])>1:
                nullable=[c for c in fk['columns'] if columns[c]['nullable']]
                check(bool(nullable)==bool(fk.get('optional')),
                      'composite FK optional flag mismatch: '+name+' '+str(fk['columns']))
                if nullable:
                    check(bool(fk.get('optional_reason')), 'optional FK reason missing: '+name)
        for expression in t['checks']:
            words=set(re.findall(r'[A-Za-z_][A-Za-z0-9_]*',re.sub(r"'[^']*'",'',expression)))
            check(words <= set(columns)|{'IS','NULL','NOT','OR','AND','IN'}, 'CHECK references: '+name+' '+expression)

    # 轮次语义必须在数据库层闭合（V3 换掉了"批次"那套约束）
    #
    # 结论的唯一键是 (run, 方案项, 轮次)。缺一列都会造成"重评覆盖历史"
    # 或"同一轮里同一个方案项存了两份"，而这两种损坏在页面上都表现为"数据看着正常"。
    results = tables['evaluation_results']
    check(['run_id', 'evaluation_plan_item_id', 'eval_round'] in results['unique_keys'],
          'eval result unique key must be (run, plan item, round)')
    rcols = {c['name']: c for c in results['columns']}
    check(not rcols['evaluation_plan_item_id']['nullable'], 'eval result plan item must be NOT NULL')
    check(not rcols['eval_round']['nullable'], 'eval result round must be NOT NULL')
    check('eval_round >= 1' in results['checks'], 'eval result round must be >= 1')

    runs = tables['evaluation_runs']
    runcols = {c['name']: c for c in runs['columns']}
    check('eval_round' in runcols, 'run must carry the current round')
    check(not runcols['eval_round']['nullable'], 'run round must be NOT NULL')
    check('eval_round >= 1' in runs['checks'], 'run round must be >= 1')
    check(not runcols['evaluation_plan_version_id']['nullable'],
          'run must freeze the plan version (V3：重评只换结论，不换"这题当时怎么跑的")')

    # Run 的 (id, experiment_id) 复合键是"跨实验串数据"的数据库层防线：
    # 删掉物理外键之后，只有它还能保证一个 Run 不会被挂到别的实验下。
    check(['id', 'experiment_id'] in runs['unique_keys'], 'run composite key')

    # 结论表**刻意不带 experiment_id**：归属只通过 run_id 表达。
    # 多存一份实验 ID 就多一个可能与 Run 不一致的冗余字段，
    # 而"结论属于哪个实验"永远应当由 Run 回答。
    check('experiment_id' not in rcols, 'eval result must not duplicate experiment_id')
    check(not rcols['run_id']['nullable'], 'eval result run must be NOT NULL')

    # V3 删除的四张表一个都不能留在字典里：留着会让"表已删"与"字典说有"同时成立
    for gone in ('evaluation_jobs', 'evaluation_job_attempts',
                 'evaluation_batches', 'evaluation_batch_runs'):
        check(gone not in tables, 'V3 removed table must be gone: ' + gone)

    for name,t in tables.items():
        for c in t['columns']:
            if c.get('generated_expression'):
                check(c['nullable'], 'generated column must be nullable for multi-NULL uniqueness: '+name+'.'+c['name'])
                check(c['name'] not in t['primary_key'], 'generated column in primary key: '+name+'.'+c['name'])

    validators={}
    for path in sorted((ROOT/'docs/contracts').glob('*.schema.json')):
        schema=json.loads(path.read_text())
        Draft202012Validator.check_schema(schema)
        check(schema['$schema'].endswith('/2020-12/schema'), 'schema dialect')
        validators[path.name.removesuffix('.schema.json')]=Draft202012Validator(schema,format_checker=fmt)
    samples={
        'dataset-case': json.loads((ROOT/'examples/dataset-cases.jsonl').read_text().splitlines()[0]),
        'offline-run': json.loads((ROOT/'examples/offline-runs.jsonl').read_text().splitlines()[0]),
        'trace-event':load('examples/trace-event.json'),
        'event-envelope':load('examples/event-envelope.json')
    }
    for name,obj in samples.items():
        check(not list(validators[name].iter_errors(obj)), 'positive sample: '+name)
    negative=[]
    def changed(name,key,value):
        obj=deepcopy(samples[name]);obj[key]=value;negative.append((name,obj))
    for name in samples:
        changed(name,'schemaVersion',2)
        changed(name,'unknownField',True)
    changed('trace-event','traceId','0'*32)
    changed('trace-event','sequenceNo',-1)
    changed('trace-event','eventType','UNREGISTERED')
    changed('trace-event','occurredAt','2026-10-17T04:00:00')
    changed('offline-run','repeatIndex',0)
    changed('offline-run','sourceRecordId','')
    changed('event-envelope','aggregateType','EXPERIMENT')
    changed('event-envelope','payload',{'jobId':samples['event-envelope']['aggregateId']})
    changed('dataset-case','input','plain text')
    obj=deepcopy(samples['offline-run']);del obj['sourceSystem'];negative.append(('offline-run',obj))
    for name,obj in negative:
        check(bool(list(validators[name].iter_errors(obj))), 'negative sample accepted: '+name)

    common=yaml.safe_load((ROOT/'docs/contracts/openapi-common.yaml').read_text())
    check(common['openapi']=='3.1.0', 'OpenAPI version')
    check(common['paths']=={}, 'components-only declaration')
    for key in ('Success','Error','Page','Ulid'):
        check(key in common['components']['schemas'], 'OpenAPI component: '+key)

    for path in iter_markdown():
        body=path.read_text()
        check(body.count('```')%2==0, 'unclosed fence: '+str(path))
        for target in re.findall(r'\]\(([^)]+)\)',body):
            if re.match(r'\w+://',target) or target.startswith('#'):
                continue
            check((path.parent/target.split('#')[0]).exists(), 'broken link: '+str(path)+' '+target)
    for i in range(1,13):
        check((ROOT/'tasks'/f'TASK-{i:03}.md').exists(),'missing task')
    dbtext=(ROOT/'docs/architecture/03-database-design.md').read_text()
    for name,t in tables.items():
        check('## '+name+'\n' in dbtext, 'dictionary table missing: '+name)
        for c in t['columns']:
            check('| '+c['name']+' | '+c['type']+' |' in dbtext, 'dictionary column missing')
    # 报告默认语义必须写死在契约里，不能随后台重评漂移
    api=(ROOT/'docs/architecture/04-api-contract.md').read_text()
    check('batchScope' in api and '默认返回初始批次' in api, 'report default batch semantics')
    # LATEST 不得静默跳过未完成或失败批次，否则"最新评测"会返回旧结论
    check('LATEST' in api and '最新创建' in api, 'LATEST means newest created batch')
    check('不得静默回退' in api, 'LATEST must not fall back silently')
    check('LATEST_COMPLETED' in api, 'latest completed scope must stay separate')
    # 2026-10-18 裁决：批量导入必须是整批原子，且重复 caseKey 必须报错而不是静默复用
    check('cases:import' in api, 'dataset cases import endpoint missing')
    check('整批要么全部写入，要么一条都不写' in api, 'import must be all-or-nothing')
    check('CASE_KEY_CONFLICT' in api and 'DUPLICATE_CASE_KEY_IN_FILE' in api,
          'import duplicate caseKey must be an explicit error')
    check('不存在"部分成功"' in api, 'partial success must be explicitly excluded')
    # 归档边必须在状态机文档与实现里同时存在，否则"文档能归档、代码不能"会长期漂移
    rel=(ROOT/'docs/architecture/06-reliability-design.md').read_text()
    check('DRAFT→ARCHIVED' in rel, 'version DRAFT->ARCHIVED transition missing in state machine doc')
    transitions=(ROOT/'repopilot-server/src/main/java/com/repopilot/common/state/Transitions.java').read_text()
    check('VersionStatus.DRAFT, VersionStatus.ARCHIVED' in transitions,
          'Transitions must allow DRAFT->ARCHIVED')
    task3=(ROOT/'tasks/TASK-003.md').read_text()
    check('整批原子' in task3, 'TASK-003 must state atomic import semantics')

    print(json.dumps({'status':'PASS','checks':checks,'tables':len(tables),'json_schemas':len(validators),'positive_samples':len(samples),'negative_samples':len(negative),'scope':'设计文件静态检查；不代表MySQL迁移或应用验收'},ensure_ascii=False,indent=2))

if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'status':'FAIL','checks':checks,'error':str(exc)},ensure_ascii=False),file=sys.stderr)
        raise SystemExit(1)

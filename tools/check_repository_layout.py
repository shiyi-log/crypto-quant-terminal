"""只读核对已提交的根目录布局和源码发布归档。"""

import argparse
import ast
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from hashlib import new as hash_new
from pathlib import Path
from tempfile import TemporaryFile


@dataclass(frozen=True)
class Launcher:
    module: str
    propagate_exit_code: bool = False

    @property
    def path(self):
        return self.module.replace('.', '/') + '.py'


LAUNCHERS = {
    'core/runtime/entrypoints/auth_service.py': Launcher('core.api.auth_service'),
    'core/runtime/entrypoints/data_sync.py': Launcher('core.storage.data_sync', True),
    'run.py': Launcher('core.runtime.manage', True),
    'core/runtime/entrypoints/market_live.py': Launcher('core.market.market_live'),
    'core/runtime/entrypoints/market_stream.py': Launcher('core.market.collection.market_stream', True),
    'core/runtime/entrypoints/serve_web.py': Launcher('core.runtime.serve_web'),
    'core/runtime/entrypoints/strategy_lab_service.py': Launcher('core.research.strategy_lab_service', True),
}
ROOT_FILES = {
    'run.py',
    '.env.example', '.gitattributes', '.gitignore', '.python-version', 'LICENSE',
    'README.md', 'THIRD_PARTY_NOTICES.md', 'pyproject.toml', 'uv.lock',
}
DOCS_AND_LICENSES = {
    '.github/pull_request_template.md', 'docs/ARCHITECTURE.md', 'docs/CODE_STANDARDS.md',
    'docs/DEVELOPMENT_INTERFACES.md', 'docs/PROJECT_STANDARDS.md', 'docs/REFACTOR_PLAN.md',
    'docs/RELEASE_PROCESS.md', 'docs/REPOSITORY_LAYOUT.md', 'vben/LICENSE',
}
# 已发布的迁移身份由旧路径对应的 Git blob 确认，迁移包仅保留一份 SQL。
SQL_BASELINE_PATHS = {
    'core/storage/sql/migrations/0001_global_baseline.sql': (
        'database/migrations/0001_global_baseline.sql', 'database/schema.sql',
    ),
    'core/demo/storage/sql/demo_schema.sql': ('database/demo_schema.sql',),
    'core/demo/exchange/binance/sql/demo_credentials_schema.sql': (
        'database/demo_credentials_schema.sql',
    ),
} | {
    f'core/demo/storage/sql/migrations/{name}.sql': (f'database/demo_migrations/{name}.sql',)
    for name in (
        '0001_demo_risk_events', '0002_risk_event_integrity', '0003_native_conditional_orders',
        '0004_entry_risk_reservations', '0005_account_evidence_archive', '0006_research_registry',
        '0007_writer_commands', '0008_research_two_stage', '0009_research_holdout_claims',
    )
}
FROZEN_LAYOUT_RESOURCES = {
    path: () for path in ('LICENSE', 'THIRD_PARTY_NOTICES.md', 'vben/LICENSE')
} | SQL_BASELINE_PATHS
SQL_DOMAINS = ('core/storage/sql/', 'core/demo/storage/sql/', 'core/demo/exchange/binance/sql/')
# 这些固定输入缺失时，策略规格或只读研究接口会降级，必须随源码归档交付。
RESEARCH_RUNTIME_RESOURCES = {
    'core/research/resources/strategy_specs.json', 'docs/S07_REVIEW_20261012.md',
    'core/research/resources/r11/snapshot/REPORT.json',
} | {
    f'core/research/resources/r11/snapshot/{track}_{name}'
    for track in ('conditional', 'unconditional')
    for name in ('REPORT.json', 'equity_state.json', 'equity_daily.jsonl', 'ledger_events.jsonl')
}



def git(repo, *args, stdout=subprocess.PIPE):
    return subprocess.run(
        ('git', '-C', str(repo), *args), stdout=stdout, stderr=subprocess.PIPE,
        check=True,
    ).stdout


def tree(repo, sha):
    items = {}
    for row in git(repo, 'ls-tree', '-rzt', sha).split(b'\0'):
        if not row:
            continue
        data, path = row.split(b'\t', 1)
        mode, kind, oid = data.decode('ascii').split()
        items[path.decode('utf-8', 'surrogateescape')] = (mode, kind, oid)
    return items


def commit(repo, value):
    return git(repo, 'rev-parse', '--verify', '--end-of-options', value + '^{commit}').decode().strip()


def is_name(node, name):
    return isinstance(node, ast.Name) and node.id == name


def matches_guard(node):
    return (
        isinstance(node, ast.If) and not node.orelse
        and isinstance(node.test, ast.Compare)
        and is_name(node.test.left, '__name__')
        and len(node.test.ops) == 1 and isinstance(node.test.ops[0], ast.Eq)
        and len(node.test.comparators) == 1
        and isinstance(node.test.comparators[0], ast.Constant)
        and node.test.comparators[0].value == '__main__'
    )


def matches_call(node, imported_as):
    return (isinstance(node, ast.Call) and is_name(node.func, imported_as)
            and not node.args and not node.keywords)


def launcher_error(source, path, launcher):
    body = ast.parse(source, filename=path).body
    if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    if len(body) == 2 and matches_guard(body[1]) and len(body[1].body) == 1:
        import_node, statement = body[0], body[1].body[0]
    elif len(body) == 1 and matches_guard(body[0]) and len(body[0].body) == 2:
        import_node, statement = body[0].body
    else:
        return '只允许模块说明、一个入口导入及 __main__ 中的一次调用'
    if (not isinstance(import_node, ast.ImportFrom) or import_node.level != 0
            or import_node.module != launcher.module or len(import_node.names) != 1
            or import_node.names[0].name != 'main'):
        return f'应从 {launcher.module} 只导入 main'
    imported_as = import_node.names[0].asname or 'main'
    if imported_as in {'__name__', '__file__', 'SystemExit'}:
        return '入口导入不可覆盖 __name__、__file__ 或 SystemExit'
    if launcher.propagate_exit_code:
        if (not isinstance(statement, ast.Raise) or statement.cause is not None
                or not isinstance(statement.exc, ast.Call)
                or not is_name(statement.exc.func, 'SystemExit')
                or len(statement.exc.args) != 1 or statement.exc.keywords):
            return '原命令需通过 raise SystemExit(main()) 传递退出码'
        call = statement.exc.args[0]
    else:
        if not isinstance(statement, ast.Expr):
            return '原命令需直接调用 main()'
        call = statement.value
    return None if matches_call(call, imported_as) else '入口调用不符合原命令合同'


def archive_errors(repo, sha, items, paths):
    algorithm = git(repo, 'rev-parse', '--show-object-format').decode().strip()
    errors = []
    checked = set()
    # 保持发布时的 Git archive 行为，并且不向工作区解压归档。
    with TemporaryFile() as archive:
        git(repo, 'archive', '--format=tar', sha, stdout=archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode='r:') as members:
            for member in members:
                name = member.name.rstrip('/')
                if name == 'risk_preflight' or name.startswith('risk_preflight/'):
                    errors.append(f'归档存在已退役根入口：{name}')
                if name not in paths:
                    continue
                if name in checked:
                    errors.append(f'归档存在重复路径：{name}')
                checked.add(name)
                if not member.isfile():
                    errors.append(f'归档成员不是普通文件：{name}')
                    continue
                digest = hash_new(algorithm)
                digest.update(f'blob {member.size}\0'.encode('ascii'))
                with members.extractfile(member) as content:
                    while chunk := content.read(65536):
                        digest.update(chunk)
                expected = items.get(name)
                if expected is None or digest.hexdigest() != expected[2]:
                    errors.append(f'归档成员与候选 blob 不一致：{name}')
    errors.extend(f'归档缺少必需文件：{name}' for name in sorted(paths - checked))
    return errors


def verify(repo, candidate, baseline=None):
    sha = commit(repo, candidate)
    items = tree(repo, sha)
    errors = []
    root_files = {name for name, (_, kind, _) in items.items() if '/' not in name and kind != 'tree'}
    errors.extend(f'根目录多余文件：{name}' for name in sorted(root_files - ROOT_FILES))
    errors.extend(f'根目录缺少必需文件：{name}' for name in sorted(ROOT_FILES - root_files))
    if 'risk_preflight' in items:
        errors.append('已退役的 risk_preflight 不能保留在根目录')
    for name in sorted(items):
        if name.startswith('database/') and name.endswith('.sql'):
            errors.append(f'SQL 必须归入所属业务包：{name}')
    required = ROOT_FILES | DOCS_AND_LICENSES | set(SQL_BASELINE_PATHS) | set(LAUNCHERS)
    required.add('core/runtime/entrypoints/__init__.py')
    required |= RESEARCH_RUNTIME_RESOURCES
    required |= {name for name, (_, kind, _) in items.items()
                 if name.startswith('core/research/resources/') and kind != 'tree'}
    required |= {name for name in items if name.startswith(SQL_DOMAINS) and name.endswith('.sql')}
    for launcher in LAUNCHERS.values():
        required.add(launcher.path)
        directory = Path(launcher.path).parent
        while directory.parts:
            required.add((directory / '__init__.py').as_posix())
            directory = directory.parent
    for path in sorted(required):
        entry = items.get(path)
        if entry is None or entry[0] not in {'100644', '100755'} or entry[1] != 'blob':
            errors.append(f'候选必须跟踪普通文件：{path}')
    for path, launcher in LAUNCHERS.items():
        implementation = items.get(launcher.path)
        if implementation and implementation[0] in {'100644', '100755'} and implementation[1] == 'blob':
            try:
                module = ast.parse(git(repo, 'cat-file', 'blob', implementation[2]), filename=launcher.path)
            except (SyntaxError, ValueError) as exc:
                errors.append(f'启动实现不是有效的 Python 源码：{launcher.path}：{exc}')
            else:
                if sum(isinstance(node, ast.FunctionDef) and node.name == 'main' for node in module.body) != 1:
                    errors.append(f'启动实现必须定义一个顶层 main 函数：{launcher.path}')
        entry = items.get(path)
        if entry is None or entry[0] not in {'100644', '100755'} or entry[1] != 'blob':
            continue
        try:
            issue = launcher_error(git(repo, 'cat-file', 'blob', entry[2]), path, launcher)
        except (SyntaxError, ValueError) as exc:
            issue = f'入口不是有效的 Python 源码：{exc}'
        if issue:
            errors.append(f'{path}：{issue}')
    if baseline:
        known = tree(repo, commit(repo, baseline))
        for path, old_paths in sorted(FROZEN_LAYOUT_RESOURCES.items()):
            original = {known[name][2] for name in (path, *old_paths) if name in known}
            if path not in items or original != {items[path][2]}:
                errors.append(f'原始 SQL 或许可证与指定基线不一致：{path}')
    errors.extend(archive_errors(repo, sha, items, required))
    return sha, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('candidate', nargs='?', default='HEAD', help='候选提交（默认 HEAD）')
    parser.add_argument('--repo', default='.', type=Path, help='Git 仓库目录（默认当前目录）')
    parser.add_argument('--baseline', help='可选：逐字节对照原始 SQL 和许可证的迁移基线')
    args = parser.parse_args()
    try:
        sha, errors = verify(args.repo, args.candidate, args.baseline)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.decode(errors='replace').strip(), file=sys.stderr)
        return 2
    if errors:
        print(f'目录验收失败：{sha}（{len(errors)} 项）', file=sys.stderr)
        print('\n'.join(errors), file=sys.stderr)
        return 1
    print(f'目录验收通过：{sha}；{len(ROOT_FILES)} 个根文件、1 个统一入口、{len(LAUNCHERS) - 1} 个内部薄入口及发布归档')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

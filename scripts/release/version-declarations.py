"""从 Git 提供的源码读取版本声明及实际迁移入口，不导入历史模块。"""

import ast
import json
import posixpath
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from fnmatch import fnmatchcase

VERSION = "backyard.version:"
MIGRATIONS = "backyard.migrations:"
CONTRACT_FILES = "backyard.contract-files:"
REVIEW = "backyard.review:"
PLAN = "backyard.plan:"
SOURCE = "backyard.source:"
ARTIFACT = "backyard.artifact:"
CLIENT_VERSION = re.compile(
    r"^// backyard\.version:([\w.-]+)\n((?:// backyard\.contract-files:[^\n]+\n)*)export const \w+ = (\d+);[ \t]*$",
    re.MULTILINE,
)


@dataclass(frozen=True)
class OrderedStep:
    signature: str
    sql_files: tuple[str, ...]


@dataclass(frozen=True)
class Version:
    number: int
    file: str
    patterns: tuple[str, ...] = ()
    review: str | None = None
    ordered: tuple[OrderedStep, ...] = ()

    def watches(self, file: str) -> bool:
        directory = posixpath.dirname(self.file)
        return file == self.file or any(
            fnmatchcase(file, pattern[1:] if pattern.startswith("/") else posixpath.join(directory, pattern))
            for pattern in self.patterns
        )


def _python_declarations(source: str, file: str, files: dict[str, str]):
    body = ast.parse(source, filename=file).body
    lines = source.splitlines()
    symbols = {}
    declarations = []
    handlers = []
    for node in body:
        if isinstance(node, ast.Assign):
            symbols.update((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols[node.name] = node
            handlers.append((node.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            handlers.extend((alias.asname or alias.name, alias.lineno) for alias in node.names)
            if node.level == 0 and node.module:
                imported_file = node.module.replace(".", "/") + ".py"
                if imported_file in files:
                    names = {alias.name: alias.asname or alias.name for alias in node.names}
                    for assignment in ast.parse(files[imported_file], filename=imported_file).body:
                        if isinstance(assignment, ast.Assign) and isinstance(assignment.value, ast.Constant):
                            symbols.update((names[target.id], assignment.value) for target in assignment.targets
                                           if isinstance(target, ast.Name) and target.id in names)
        elif isinstance(node, ast.AnnAssign):
            declarations.append(node)
        elif isinstance(node, ast.ClassDef):
            declarations.extend(member for member in node.body if isinstance(member, ast.AnnAssign))
    for node in declarations:
        annotation = node.annotation
        if not (isinstance(annotation, ast.Subscript) and isinstance(annotation.slice, ast.Tuple)
                and ast.unparse(annotation.value) in {"Annotated", "typing.Annotated"}):
            continue
        metadata = [part.value for part in annotation.slice.elts[1:]
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)]
        tags = [item for item in metadata if item.startswith((VERSION, MIGRATIONS))]
        if not tags:
            continue
        location = f"{file}:{node.lineno}"
        if len(tags) != 1 or not isinstance(node.target, ast.Name) or node.value is None:
            raise ValueError(f"{location} 的版本或迁移声明有歧义")
        yield tags[0], node.value, metadata, symbols, location
    for name, lineno in handlers:
        index = lineno - 2
        metadata = []
        while index >= 0 and lines[index].lstrip().startswith("# backyard."):
            metadata.append(lines[index].strip().removeprefix("# "))
            index -= 1
        tag = _metadata(metadata, MIGRATIONS)
        if tag:
            yield MIGRATIONS + tag, ast.Name(id=name), metadata, symbols, f"{file}:{lineno}"


def _metadata(metadata: list[str], prefix: str) -> str | None:
    return next((item[len(prefix):] for item in metadata if item.startswith(prefix)), None)


def _step(expression: ast.expr, symbols: dict, file: str) -> OrderedStep:
    # 有序库清单按位置版本化。同文件的回调体及其直接引用的 SQL 也是原步骤的一部分。
    target = symbols.get(expression.id, expression) if isinstance(expression, ast.Name) else expression
    sql_files = {
        posixpath.join(posixpath.dirname(file), node.args[1].value)
        for node in ast.walk(target)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "load_sql"
        and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
    }
    if isinstance(expression, ast.Constant):
        sql_files.add(posixpath.join(posixpath.dirname(file), expression.value))
    signature = ast.dump(expression)
    if target is not expression:
        signature += ast.dump(target)
    return OrderedStep(signature, tuple(sorted(sql_files)))


def _version(value: ast.expr, metadata: list[str], symbols: dict, location: str, file: str) -> Version:
    patterns = tuple(item[len(CONTRACT_FILES):] for item in metadata if item.startswith(CONTRACT_FILES))
    review = _metadata(metadata, REVIEW)
    if isinstance(value, ast.Tuple) and value.elts and all(
        isinstance(step, (ast.Call, ast.Name)) or isinstance(step, ast.Constant) and isinstance(step.value, str)
        for step in value.elts
    ):
        return Version(len(value.elts), file, patterns, review, tuple(
            _step(step, symbols, file) for step in value.elts
        ))
    if isinstance(value, ast.Constant) and type(value.value) is int and value.value >= 0:
        return Version(value.value, file, patterns, review)
    raise ValueError(f"{location} 版本声明须使用非负整数字面量或原有有序迁移元组")


def _fixed_steps(tag: str, value: ast.expr, metadata: list[str], symbols: dict, location: str, file: str):
    contract, *single_edge = tag.removeprefix(MIGRATIONS).split(":")
    plan = _metadata(metadata, PLAN)
    source_symbols = [item[len(SOURCE):] for item in metadata if item.startswith(SOURCE)]
    artifact = _metadata(metadata, ARTIFACT)
    source_commits = []
    for source_symbol in source_symbols:
        if source_symbol not in symbols:
            raise ValueError(f"{location} 找不到维护方案来源常量：{source_symbol}")
        commit = ast.literal_eval(symbols[source_symbol])
        if not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40,64}", commit):
            raise ValueError(f"{location} 维护方案来源须引用完整提交 SHA")
        if commit in source_commits:
            raise ValueError(f"{location} 重复登记维护方案来源：{commit}")
        source_commits.append(commit)
    # 由原 owner 启动时直接调用的转换可以只登记版本边和实现。
    direct_handler = isinstance(value, ast.Name) and isinstance(
        symbols.get(value.id), (ast.FunctionDef, ast.AsyncFunctionDef),
    )
    if not plan and (not single_edge or not direct_handler or source_commits or artifact):
        raise ValueError(f"{location} 显式转换缺少维护方案")
    if single_edge:
        steps = [(tuple(map(int, single_edge)), value)]
    elif isinstance(value, ast.Dict):
        steps = [(ast.literal_eval(key), handler) for key, handler in zip(value.keys, value.values, strict=True)]
    else:
        raise TypeError(f"{location} 迁移登记须使用字典字面量或带版本对的函数引用")
    for edge, handler in steps:
        if not (isinstance(edge, tuple) and len(edge) == 2 and all(type(n) is int for n in edge)
                and 0 <= edge[0] <= edge[1] and isinstance(handler, (ast.Name, ast.Attribute))):
            raise ValueError(f"{location} 转换须登记非递减版本对及实际函数引用")
        if edge[0] == edge[1] and not (plan and artifact):
            raise ValueError(f"{location} 同版维护须登记所属方案及资产")
        start, end = edge
        info = {
            "from": start, "to": end, "plan": plan, "artifact": artifact,
            "source_commit": source_commits[0] if source_commits else None,
            "handler": ast.unparse(handler), "declared_in": file,
        }
        if len(source_commits) > 1:
            info["source_commits"] = source_commits
        yield contract, (plan or "", artifact or "", start, end), info


def _read(files: dict[str, str]):
    versions = {}
    migrations = defaultdict(dict)

    def register(contract: str, version: Version) -> None:
        if not contract or contract in versions:
            raise ValueError(f"{version.file} 存在空或重复的契约 ID：{contract}")
        versions[contract] = version

    for file, source in files.items():
        if file.endswith(".ts"):
            source = source.replace("\r\n", "\n")
            matches = CLIENT_VERSION.findall(source)
            for contract, tags, number in matches:
                patterns = tuple(line.removeprefix("// " + CONTRACT_FILES) for line in tags.splitlines())
                register(contract, Version(int(number), file, patterns, review="client-reading-state"))
            if source.count("// " + VERSION) != len(matches):
                raise ValueError(f"{file} 客户端版本标记须紧贴导出的整数常量")
            continue
        for tag, value, metadata, symbols, location in _python_declarations(source, file, files):
            if tag.startswith(VERSION):
                register(tag.removeprefix(VERSION), _version(value, metadata, symbols, location, file))
                continue
            for contract, key, info in _fixed_steps(tag, value, metadata, symbols, location, file):
                if key in migrations[contract]:
                    raise ValueError(f"{location} 维护方案内重复登记转换：{contract} {key}")
                migrations[contract][key] = info
    return versions, migrations


def _status(old: Version | None, new: Version | None, files: list[str],
            modified_steps: list[int], fixed: list[dict], added: list[dict]) -> tuple[str, list[int] | None]:
    if old is None:
        return "missing-source-declaration", None
    if new is None:
        return "missing-target-declaration", None
    if modified_steps or bool(old.ordered) != bool(new.ordered):
        return "ordered-history-changed", None
    if old.number == new.number:
        if any(step["from"] == step["to"] == new.number for step in added):
            direct = [step for step in fixed if step["from"] == step["to"] == new.number]
            return ("fixed-maintenance-review" if any(step["matches_source_ref"] for step in direct)
                    else "fixed-maintenance-source-mismatch"), None
        return ("same-version-contract-files-changed" if files else "unchanged"), None
    if new.review:
        return "contract-version-changed", None
    if old.number > new.number:
        return "version-decreased", None
    if new.ordered:
        return "ordered-path-registered", list(range(old.number, new.number + 1))
    direct = [step for step in fixed if step["from"] == old.number and step["to"] == new.number]
    if direct:
        return ("fixed-maintenance-review" if any(step["matches_source_ref"] is not False for step in direct)
                else "fixed-maintenance-source-mismatch"), None
    return "migration-path-missing", None


def compare(before: dict[str, str], after: dict[str, str], changed_files: list[str], source_commit: str) -> list[dict]:
    old_versions, old_migrations = _read(before)
    new_versions, new_migrations = _read(after)
    contracts = old_versions.keys() | new_versions.keys() | old_migrations.keys() | new_migrations.keys()
    results = []
    changed = set(changed_files)
    for contract in sorted(contracts):
        old, new = old_versions.get(contract), new_versions.get(contract)
        previous, current = old_migrations.get(contract, {}), new_migrations.get(contract, {})
        declarations = [version for version in (old, new) if version is not None]
        files = sorted(file for file in changed_files if any(version.watches(file) for version in declarations))
        modified_steps = [
            index for index, (left, right) in enumerate(zip(old.ordered, new.ordered, strict=False), start=1)
            if left != right or changed.intersection(right.sql_files)
        ] if old and new else []
        fixed = [
            {**step, "matches_source_ref": source_commit in step.get("source_commits", [step["source_commit"]])
             if step["source_commit"] else None}
            for _, step in sorted(current.items())
        ]
        # 旧发行没有声明时，只接受新 owner 显式登记且匹配完整来源提交的唯一版本边。
        historical = [step for step in fixed if step["matches_source_ref"] and new is not None
                      and step["from"] < step["to"] == new.number]
        if old is None and len(historical) == 1:
            old = Version(historical[0]["from"], new.file)
        added = [current[edge] for edge in sorted(current.keys() - previous.keys())]
        status, path = _status(old, new, files, modified_steps, fixed, added)
        results.append({
            "id": contract, "from_version": old.number if old else None, "to_version": new.number if new else None,
            "status": status, "review": (new or old).review if (new or old) else None,
            "changed_contract_files": files, "registered_path": path, "changed_ordered_steps": modified_steps,
            "fixed_migrations": fixed,
            "added_migrations": added,
            "removed_migrations": [previous[edge] for edge in sorted(previous.keys() - current.keys())],
        })
    return results


if __name__ == "__main__":
    request = json.load(sys.stdin.buffer)
    print(json.dumps(compare(request["before"], request["after"], request["changedFiles"], request["from"])))

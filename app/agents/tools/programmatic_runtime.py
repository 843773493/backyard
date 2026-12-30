"""受限的程序化工具编排解释器。

这里只解释有限的 Python 表达式和语句；用户代码不会传给 Python 编译器执行。
"""

from __future__ import annotations

import ast
import asyncio
import json
import math
import operator
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

Dispatch = Callable[[list[tuple[str, dict]]], Awaitable[list[dict]]]

MAX_SOURCE_LENGTH = 32_000
MAX_STEPS = 20_000
MAX_CALLS = 100
MAX_OUTPUT_BYTES = 256_000
MAX_DATA_NODES = 10_000
MAX_DATA_DEPTH = 64
YIELD_EVERY_STEPS = 64

ALLOWED_AST_TYPES = (
    ast.Module,
    ast.Expr,
    ast.Assign,
    ast.AnnAssign,
    ast.If,
    ast.For,
    ast.While,
    ast.Return,
    ast.Pass,
    ast.Constant,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Subscript,
    ast.Slice,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.IfExp,
    ast.Call,
    ast.Load,
    ast.Store,
)


class ProgramError(ValueError):
    """程序语法或执行失败。"""


class ProgramLimitError(ProgramError):
    """程序超过执行预算。"""


@dataclass
class _Return:
    value: object


class _Interpreter:
    def __init__(self, dispatch: Dispatch) -> None:
        self.dispatch = dispatch
        self.variables: dict[str, object] = {}
        self.steps = 0
        self.calls = 0
        self.result_bytes = 0

    async def step(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise ProgramLimitError("程序执行步数超过上限")
        if self.steps % YIELD_EVERY_STEPS == 0:
            await asyncio.sleep(0)

    async def execute(self, body: list[ast.stmt]) -> _Return | None:
        for statement in body:
            result = await self.statement(statement)
            if isinstance(result, _Return):
                return result
        return None

    async def statement(self, node: ast.stmt) -> _Return | None:
        await self.step()
        if isinstance(node, ast.Assign):
            value = await self.expression(node.value)
            self.assign(node.targets[0], value)
            return None
        if isinstance(node, ast.AnnAssign):
            if node.value is None:
                raise ProgramError("变量声明必须同时赋值")
            self.assign(node.target, await self.expression(node.value))
            return None
        if isinstance(node, ast.Expr):
            await self.expression(node.value)
            return None
        if isinstance(node, ast.If):
            branch = node.body if await self.expression(node.test) else node.orelse
            return await self.execute(branch)
        if isinstance(node, ast.For):
            values = await self.expression(node.iter)
            if not isinstance(values, (list, tuple, str)):
                raise ProgramError("for 只能遍历列表、元组或字符串")
            for value in values:
                await self.step()
                self.assign(node.target, value)
                result = await self.execute(node.body)
                if result is not None:
                    return result
            return await self.execute(node.orelse)
        if isinstance(node, ast.While):
            while await self.expression(node.test):
                await self.step()
                result = await self.execute(node.body)
                if result is not None:
                    return result
            return await self.execute(node.orelse)
        if isinstance(node, ast.Return):
            return _Return(None if node.value is None else await self.expression(node.value))
        if isinstance(node, ast.Pass):
            return None
        raise ProgramError(f"不支持语句：{type(node).__name__}")

    def assign(self, target: ast.expr, value: object) -> None:
        if isinstance(target, ast.Name):
            self.check_data(self.variables | {target.id: value})
            self.variables[target.id] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            if not isinstance(value, (tuple, list)) or len(target.elts) != len(value):
                raise ProgramError("解包赋值的值和目标数量不匹配")
            for item, item_value in zip(target.elts, value, strict=True):
                self.assign(item, item_value)
            return
        raise ProgramError("只允许给局部变量赋值")

    async def expression(self, node: ast.expr) -> object:
        await self.step()
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            try:
                return self.variables[node.id]
            except KeyError as error:
                raise ProgramError(f"未定义变量：{node.id}") from error
        if isinstance(node, (ast.List, ast.Tuple)):
            if len(node.elts) > MAX_DATA_NODES:
                raise ProgramLimitError("容器元素数量超过上限")
            values = [await self.expression(item) for item in node.elts]
            result = values if isinstance(node, ast.List) else tuple(values)
            self.check_data(result)
            return result
        if isinstance(node, ast.Dict):
            if len(node.keys) > MAX_DATA_NODES:
                raise ProgramLimitError("容器元素数量超过上限")
            # 键和值都可能调用业务工具，按 Python 的逐项顺序求值。
            result = {}
            for key_node, value_node in zip(node.keys, node.values, strict=True):
                assert key_node is not None  # 预检已排除字典展开。
                key = await self.expression(key_node)
                if not isinstance(key, str):
                    raise ProgramError("字典键必须是字符串")
                result[key] = await self.expression(value_node)
            self.check_data(result)
            return result
        if isinstance(node, ast.Subscript):
            container = await self.expression(node.value)
            index = await self.expression(node.slice)
            if not isinstance(container, (dict, list, tuple, str)) or not isinstance(index, (str, int, slice)):
                raise ProgramError("仅允许对数据容器使用整数、字符串索引或切片")
            try:
                return container[index]
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise ProgramError(f"索引越界或键不存在：{index!r}") from error
        if isinstance(node, ast.Slice):
            lower = None if node.lower is None else await self.expression(node.lower)
            upper = None if node.upper is None else await self.expression(node.upper)
            step = None if node.step is None else await self.expression(node.step)
            if any(item is not None and not isinstance(item, int) for item in (lower, upper, step)):
                raise ProgramError("切片参数必须是整数")
            return slice(lower, upper, step)
        if isinstance(node, ast.BinOp):
            left, right = await self.expression(node.left), await self.expression(node.right)
            if (
                isinstance(node.op, ast.Add)
                and isinstance(left, (str, list, tuple))
                and isinstance(right, (str, list, tuple))
            ):
                maximum = MAX_OUTPUT_BYTES // 6 if isinstance(left, str) else MAX_DATA_NODES
                if len(left) + len(right) > maximum:
                    raise ProgramLimitError("中间值超过上限")
            if isinstance(node.op, ast.Mult):
                for sequence, count in ((left, right), (right, left)):
                    if (
                        isinstance(sequence, (str, list, tuple))
                        and isinstance(count, int)
                        and count > 0
                        and len(sequence) * count
                        > (MAX_OUTPUT_BYTES // 6 if isinstance(sequence, str) else MAX_DATA_NODES)
                    ):
                        raise ProgramLimitError("中间值超过上限")
            if isinstance(node.op, ast.Mod) and isinstance(left, str):
                raise ProgramError("不支持字符串格式化")
            if isinstance(left, int) and isinstance(right, int) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
                projected_bits = (
                    max(left.bit_length(), right.bit_length()) + 1
                    if isinstance(node.op, (ast.Add, ast.Sub))
                    else left.bit_length() + right.bit_length()
                )
                if projected_bits > 4096:
                    raise ProgramLimitError("整数位数超过上限")
            operations = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                          ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
                          ast.Mod: operator.mod}
            operation = operations.get(type(node.op))
            if operation is None:
                raise ProgramError("不支持该算术运算")
            try:
                result = operation(left, right)
            except (ArithmeticError, TypeError) as error:
                raise ProgramError(f"算术运算失败：{error}") from error
            self.check_data(result)
            return result
        if isinstance(node, ast.UnaryOp):
            value = await self.expression(node.operand)
            operations = {ast.Not: operator.not_, ast.USub: operator.neg, ast.UAdd: operator.pos}
            operation = operations.get(type(node.op))
            if operation is None:
                raise ProgramError("不支持该一元运算")
            try:
                result = operation(value)
            except TypeError as error:
                raise ProgramError(f"一元运算失败：{error}") from error
            self.check_data(result)
            return result
        if isinstance(node, ast.BoolOp):
            value: object = isinstance(node.op, ast.And)
            for item in node.values:
                value = await self.expression(item)
                if isinstance(node.op, ast.And) and not value:
                    return value
                if isinstance(node.op, ast.Or) and value:
                    return value
            return value
        if isinstance(node, ast.Compare):
            left = await self.expression(node.left)
            comparisons = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                           ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
                           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
            for operation_node, right_node in zip(node.ops, node.comparators, strict=True):
                operation = comparisons.get(type(operation_node))
                if operation is None:
                    raise ProgramError("不支持该比较运算")
                right = await self.expression(right_node)
                try:
                    if not operation(left, right):
                        return False
                except (TypeError, ValueError) as error:
                    raise ProgramError(f"比较失败：{error}") from error
                left = right
            return True
        if isinstance(node, ast.IfExp):
            chosen = node.body if await self.expression(node.test) else node.orelse
            return await self.expression(chosen)
        if isinstance(node, ast.Call):
            return await self.call(node)
        raise ProgramError(f"不支持表达式：{type(node).__name__}")

    async def call(self, node: ast.Call) -> object:
        assert isinstance(node.func, ast.Name)  # 预检只接受两个具名原语。
        if node.func.id == "call":
            name, arguments = await self.expression(node.args[0]), await self.expression(node.args[1])
            requests = [self.request((name, arguments))]
        else:
            value = await self.expression(node.args[0])
            if not isinstance(value, (list, tuple)):
                raise ProgramError("parallel 参数必须是调用对列表")
            requests = [self.request(item) for item in value]
        self.calls += len(requests)
        if self.calls > MAX_CALLS:
            raise ProgramLimitError("子调用总数超过上限")
        results = await self.dispatch(requests)
        if len(results) != len(requests):
            raise ProgramError("dispatch 返回项数与请求不一致")
        size = self.check_data(results)
        self.result_bytes += size
        if self.result_bytes > MAX_OUTPUT_BYTES:
            raise ProgramLimitError("累计子调用结果超过字节上限")
        return results[0] if node.func.id == "call" else results

    @staticmethod
    def check_data(value: object) -> int:
        """在 JSON 序列化前约束数据树，避免重复引用放大瞬时分配。"""
        stack: list[tuple[object, int, bool]] = [(value, 0, False)]
        active: set[int] = set()
        nodes = 0
        estimate = 0
        while stack:
            item, depth, leaving = stack.pop()
            if leaving:
                active.remove(id(item))
                continue
            nodes += 1
            if nodes > MAX_DATA_NODES:
                raise ProgramLimitError("数据节点数量超过上限")
            if depth > MAX_DATA_DEPTH:
                raise ProgramLimitError("数据嵌套深度超过上限")
            if item is None or isinstance(item, bool):
                estimate += 5
            elif isinstance(item, int):
                if item.bit_length() > 4096:
                    raise ProgramLimitError("整数位数超过上限")
                estimate += max(1, math.ceil(item.bit_length() * math.log10(2))) + 1
            elif isinstance(item, float):
                if not math.isfinite(item):
                    raise ProgramError("不允许非有限浮点数")
                estimate += 32
            elif isinstance(item, str):
                try:
                    estimate += len(item.encode("utf-8")) * 6 + 2
                except UnicodeEncodeError as error:
                    raise ProgramError("字符串包含无效 Unicode") from error
            elif isinstance(item, (list, tuple, dict)):
                identity = id(item)
                if identity in active:
                    raise ProgramError("不允许循环数据引用")
                active.add(identity)
                stack.append((item, depth, True))
                if isinstance(item, dict):
                    if not all(isinstance(key, str) for key in item):
                        raise ProgramError("字典键必须是字符串")
                    estimate += 2 + len(item) * 2
                    stack.extend((child, depth + 1, False) for pair in item.items() for child in pair)
                else:
                    estimate += 2 + len(item)
                    stack.extend((child, depth + 1, False) for child in item)
            else:
                raise ProgramError("只允许 JSON 数据")
            if estimate > MAX_OUTPUT_BYTES:
                raise ProgramLimitError("数据大小超过上限")
        return estimate

    @staticmethod
    def request(value: object) -> tuple[str, dict]:
        if not isinstance(value, tuple) or len(value) != 2:
            raise ProgramError("每项调用必须是 (工具名, 参数字典)")
        name, arguments = value
        if not isinstance(name, str) or not name or not isinstance(arguments, dict):
            raise ProgramError("工具名必须是非空字符串，参数必须是字典")
        if name == "run_code":
            raise ProgramError("程序不能递归调用 run_code")
        if not all(isinstance(key, str) for key in arguments):
            raise ProgramError("工具参数名必须是字符串")
        return name, arguments


async def execute_program(
    code: str,
    *,
    dispatch: Dispatch,
) -> object:
    """解释一次受限编排程序，所有业务调用均交给宿主 dispatch。"""
    if len(code) > MAX_SOURCE_LENGTH:
        raise ProgramLimitError("程序源码超过长度上限")
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, RecursionError) as error:
        reason = error.msg if isinstance(error, SyntaxError) else "语法嵌套过深"
        raise ProgramError(f"程序语法错误：{reason}") from error
    interpreter = _Interpreter(dispatch)
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    node_count = 0
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if node_count > MAX_DATA_NODES:
            raise ProgramLimitError("语法树节点数量超过上限")
        if depth > MAX_DATA_DEPTH:
            raise ProgramLimitError("表达式嵌套深度超过上限")
        if not isinstance(node, ALLOWED_AST_TYPES):
            raise ProgramError(f"不支持语法：{type(node).__name__}")
        if isinstance(node, ast.Constant):
            interpreter.check_data(node.value)
        if isinstance(node, ast.Dict) and None in node.keys:
            raise ProgramError("不支持字典展开")
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            raise ProgramError("只允许给局部变量赋值")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in {"call", "parallel"}:
                raise ProgramError("只允许调用 call 和 parallel")
            if node.keywords:
                raise ProgramError("不支持关键字参数")
            expected_arguments = 2 if node.func.id == "call" else 1
            if len(node.args) != expected_arguments:
                raise ProgramError(f"{node.func.id} 参数数量不正确")
            if (
                node.func.id == "call"
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "run_code"
            ):
                raise ProgramError("程序不能递归调用 run_code")
        if isinstance(node, ast.Assign) and len(node.targets) != 1:
            raise ProgramError("只允许单目标赋值")
        if isinstance(node, ast.AnnAssign) and node.value is None:
            raise ProgramError("变量声明必须同时赋值")
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    returned = await interpreter.execute(tree.body)
    result = returned.value if returned is not None else None
    interpreter.check_data(result)
    try:
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise ProgramError("程序返回值必须由 JSON 数据组成") from error
    if len(encoded.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise ProgramLimitError("程序返回值超过字节上限")
    return result

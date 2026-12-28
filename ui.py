"""Android uiautomator XML 解析基础层。仅内存解析，不保存原始页面。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from xml.etree import ElementTree as ET

TAOBAO_PACKAGE = 'com.taobao.taobao'
BOUNDS_RE = re.compile(r'\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]')

BLOCK = (
    r'请先登录|立即登录|登录后|滑动验证|安全验证|访问受限|访问频繁|操作频繁|验证码|'
    r'拖动滑块|异常访问|请完成验证|请登录|风险提示|账号异常|行为验证|人机验证|'
    r'身份验证|二次验证|验证失败|访问异常|拖放|指定区域|完成拼图|图片验证|'
    r'请完成安全验证|点击完成验证|点选.*文字|拖动.*完成|安全验证页|'
    r'本机号码一键登录|手机号一键登录|账号登录|切换账号|其他登录方式|'
    r'短信验证码登录|密码登录|选择登录账号'
)
BLOCK_RE = re.compile(BLOCK)


class AccessBlocked(ValueError):
    """明确的登录、验证码或访问限制。调用方必须立即停止并保留断点。"""

    def __init__(self, reason: str):
        super().__init__(f'检测到访问限制或验证（{reason}），已停止。请在手机上人工核实，程序不会自动绕过。')
        self.reason = reason


@dataclass
class UINode:
    package: str = ''
    cls: str = ''
    rid: str = ''
    text: str = ''
    desc: str = ''
    raw_text: str = ''
    raw_desc: str = ''
    clickable: bool = False
    scrollable: bool = False
    password: bool = False
    bounds: tuple[int, int, int, int] | None = None
    parent: 'UINode | None' = field(default=None, repr=False)
    children: list['UINode'] = field(default_factory=list, repr=False)

    def own_lines(self) -> list[str]:
        return [s for s in (self.text.strip(), self.desc.strip()) if s]

    def iter_subtree(self):
        yield self
        for child in self.children:
            yield from child.iter_subtree()

    def subtree_lines(self) -> list[str]:
        out: list[str] = []
        for node in self.iter_subtree():
            for s in node.own_lines():
                if not out or out[-1] != s:
                    out.append(s)
        return out

    def area(self) -> int:
        if not self.bounds:
            return 0
        x1, y1, x2, y2 = self.bounds
        return max(0, x2 - x1) * max(0, y2 - y1)

    def center(self) -> tuple[int, int] | None:
        if not self.bounds:
            return None
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    def contains(self, x: int, y: int) -> bool:
        if not self.bounds:
            return False
        x1, y1, x2, y2 = self.bounds
        return x1 <= x < x2 and y1 <= y < y2


class UI:
    def __init__(self, roots: list[UINode], all_nodes: list[UINode]):
        self.roots = roots
        self.all_nodes = all_nodes
        self.taobao = [n for n in all_nodes if n.package == TAOBAO_PACKAGE]
        self._words: list[str] | None = None

    def words(self) -> list[str]:
        if self._words is None:
            out: list[str] = []
            for node in self.taobao:
                for s in node.own_lines():
                    if not out or out[-1] != s:
                        out.append(s)
            self._words = out
        return self._words

    def joined(self) -> str:
        return ' '.join(self.words())

    def signature(self) -> str:
        """当前屏幕可见文本签名，用于判断是否滚动/切换。"""
        return '\x1f'.join(self.words())

    def max_extent(self) -> tuple[int, int]:
        xs = [n.bounds[2] for n in self.taobao if n.bounds]
        ys = [n.bounds[3] for n in self.taobao if n.bounds]
        return (max(xs) if xs else 0), (max(ys) if ys else 0)

    def assert_usable(self) -> None:
        for node in self.all_nodes:
            if node.password:
                raise ValueError('敏感页面（密码输入），已暂停')
        words = self.words()
        if not words:
            raise ValueError('未识别淘宝页面，请检查 USB 授权、手机解锁和淘宝前台页面。')
        m = BLOCK_RE.search(self.joined())
        if m:
            raise AccessBlocked(m.group(0))
        # 登录/验证页面即使没有命中关键词也不处理；只输入节点为空时同样拒绝。


def _parse_bounds(value: str) -> tuple[int, int, int, int] | None:
    m = BOUNDS_RE.fullmatch((value or '').strip())
    if not m:
        return None
    b = tuple(int(x) for x in m.groups())
    if b[2] <= b[0] or b[3] <= b[1] or min(b) < 0:
        return None
    return b  # type: ignore[return-value]


def parse_ui(raw: bytes | str) -> UI:
    if isinstance(raw, bytes):
        text = raw.decode('utf-8', 'replace')
    else:
        text = raw
    start, end = text.find('<hierarchy'), text.rfind('</hierarchy>')
    if start < 0 or end < 0:
        raise ValueError('无法读取页面结构，请检查 USB 授权、手机解锁和淘宝页面。')
    try:
        root = ET.fromstring(text[start:end + len('</hierarchy>')])
    except ET.ParseError as exc:
        raise ValueError('页面结构解析失败，请重试') from exc

    roots: list[UINode] = []
    all_nodes: list[UINode] = []

    def build(el: ET.Element, parent: UINode | None) -> UINode | None:
        if el.tag != 'node':
            for child in el:
                build(child, parent)
            return None
        node = UINode(
            package=el.get('package', ''),
            cls=el.get('class', ''),
            rid=el.get('resource-id', ''),
            text=(el.get('text') or '').strip(),
            desc=(el.get('content-desc') or '').strip(),
            raw_text=el.get('text') or '',
            raw_desc=el.get('content-desc') or '',
            clickable=el.get('clickable') == 'true',
            scrollable=el.get('scrollable') == 'true',
            password=el.get('password') == 'true',
            bounds=_parse_bounds(el.get('bounds', '')),
            parent=parent,
        )
        all_nodes.append(node)
        if parent is None:
            roots.append(node)
        else:
            parent.children.append(node)
        for child in el:
            build(child, node)
        return node

    for child in root:
        build(child, None)
    return UI(roots, all_nodes)


def make_node(text: str = '', desc: str = '', *, clickable: bool = False,
              scrollable: bool = False, bounds: tuple[int, int, int, int] | None = None,
              package: str = TAOBAO_PACKAGE, cls: str = 'android.widget.TextView',
              rid: str = '') -> UINode:
    """供测试和回放构造节点。"""
    return UINode(package=package, cls=cls, rid=rid, text=text, desc=desc,
                  clickable=clickable, scrollable=scrollable, bounds=bounds)


def xml_escape(value: str) -> str:
    return (value.replace('&', '&amp;').replace('"', '&quot;')
            .replace('<', '&lt;').replace('>', '&gt;'))


def node_xml(text: str = '', desc: str = '', *, clickable: bool = False,
             scrollable: bool = False, bounds: tuple[int, int, int, int] | None = None,
             package: str = TAOBAO_PACKAGE, cls: str = 'android.widget.TextView',
             rid: str = '', children: str = '') -> str:
    attrs = [
        f'package="{xml_escape(package)}"', f'class="{xml_escape(cls)}"',
        f'resource-id="{xml_escape(rid)}"', f'text="{xml_escape(text)}"',
        f'content-desc="{xml_escape(desc)}"',
        f'clickable="{"true" if clickable else "false"}"',
        f'scrollable="{"true" if scrollable else "false"}"',
    ]
    if bounds:
        attrs.append(f'bounds="[{bounds[0]},{bounds[1]}][{bounds[2]},{bounds[3]}]"')
    return f'<node {" ".join(attrs)}>{children}</node>'


def hierarchy(*parts: str) -> bytes:
    return ('<hierarchy rotation="0">' + ''.join(parts) + '</hierarchy>completed').encode('utf-8')


def safe_clickable(node: UINode) -> UINode | None:
    """返回自身或最近的 clickable 祖先。"""
    cur: UINode | None = node
    while cur is not None:
        if cur.clickable and cur.bounds:
            return cur
        cur = cur.parent
    return None


def clickable_descendant(node: UINode) -> UINode | None:
    for child in node.iter_subtree():
        if child is not node and child.clickable and child.bounds:
            return child
    return None

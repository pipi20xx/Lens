import os
import re
from typing import List, Set, Any, Optional

class BackupFilter:
    def __init__(self, ignore_patterns: List[str]):
        self.ignore_patterns = ignore_patterns or []
        # 将通配符转换为正则，例如 *.log -> .*
        self.regex_patterns = [self._wildcard_to_regex(p) for p in self.ignore_patterns]

    def _wildcard_to_regex(self, pattern: str) -> Any:
        """将简单的通配符转换为正则表达式"""
        # 处理路径分隔符
        p = pattern.replace('\\', '/')
        # 转义正则特殊字符，但保留 * 和 ?
        p = re.escape(p).replace(r'\*', '.*').replace(r'\?', '.')
        # 改进：支持路径片段匹配
        # 如果模式不含 /，则匹配文件名或路径中的任何一级目录名
        # 例如 .git 将匹配 .git/config 或 src/.git/HEAD
        if '/' not in pattern:
            return re.compile(f"(^|/){p}(/|$)", re.IGNORECASE)
        return re.compile(f"^{p}", re.IGNORECASE)

    def is_ignored(self, path: str, is_dir: bool = False) -> bool:
        """判断路径是否应该被忽略"""
        # 统一使用正斜杠
        path = path.replace('\\', '/')
        name = os.path.basename(path)

        for regex in self.regex_patterns:
            # 基础匹配：匹配文件名或全路径
            if regex.search(path) or regex.search(name):
                return True
        return False

    @staticmethod
    def _norm_rel(p: str) -> str:
        return (p or "").replace('\\', '/').strip().strip('/')

    def _match_include(self, rel_path: str, include_list: List[str]) -> bool:
        """rel_path（相对源根目录）是否落在任一 include 路径内。"""
        rel = self._norm_rel(rel_path)
        for inc in include_list:
            inc = self._norm_rel(inc)
            if not inc:
                return True
            if rel == inc or rel.startswith(inc + "/"):
                return True
        return False

    def generate_file_list(self, root_path: str, list_file_path: str, include_paths: Optional[List[str]] = None) -> int:
        """
        递归扫描目录，生成待压缩文件清单。
        include_paths：只备份源目录下这些相对子路径（目录或文件）；为空 = 整个源目录。
        返回扫描到的文件总数。
        """
        count = 0
        root_abs = os.path.abspath(root_path)
        base_dir = os.path.dirname(root_abs)

        include_list = [p for p in (include_paths or []) if self._norm_rel(p)]
        seen: Set[str] = set()

        def write_entry(full_path: str):
            nonlocal count
            if self.is_ignored(full_path):
                return
            rel = os.path.relpath(full_path, start=base_dir)
            if rel in seen:
                return
            seen.add(rel)
            f.write(rel + '\n')
            count += 1

        with open(list_file_path, 'w', encoding='utf-8') as f:
            targets = include_list if include_list else [""]
            for inc in targets:
                inc = self._norm_rel(inc)
                full = os.path.join(root_abs, inc) if inc else root_abs

                if os.path.isfile(full):
                    write_entry(full)
                    continue
                if not os.path.isdir(full):
                    continue

                for root, dirs, files in os.walk(full, topdown=True):
                    # 实时修改 dirs 列表可以实现跳过整个文件夹的递归
                    dirs[:] = [d for d in dirs if not self.is_ignored(os.path.join(root, d), is_dir=True)]
                    for file in files:
                        write_entry(os.path.join(root, file))
        return count

    def filter_paths(self, paths: List[str], include_paths: Optional[List[str]] = None) -> List[str]:
        """过滤给定的路径列表（远程备份用），返回符合条件且落在 include 范围内的路径。"""
        include_list = [p for p in (include_paths or []) if self._norm_rel(p)]
        result = []
        for p in paths:
            if not p or p.strip() == "":
                continue
            if self.is_ignored(p):
                continue
            if include_list and not self._match_include(p, include_list):
                continue
            result.append(p)
        return result

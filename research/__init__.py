"""M0.2-A 新采集核心包：独立数据库、证据优先、L1/L2。

约束：
- 不读取、不修改、不迁移旧调查数据库（samples.sqlite / artifacts 下的旧库）。
- 旧别名不导入；商品身份仅以详情页 Intent 的 item_id 为准。
- 原始证据只追加；解析/清洗/派生字段不覆盖原文。
- L3/L4 不在本包实现范围内。
"""

__all__ = [
    'util', 'evidence', 'store', 'parsing', 'sku', 'runner', 'device', 'sku_real', 'cli',
    'l2_parsing',
]
SCHEMA_VERSION = 'research_v1'

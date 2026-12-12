"""业务路由汇总：固定前缀的交接路由先注册，通用模块资源路由随后分派。"""
from __future__ import annotations

from app.routers import handoff, resource, pipeline

# handoff 模块导出两个路由器（交接包 + 接班补审），其余模块各一个 .router
ROUTERS = [handoff, resource, pipeline]

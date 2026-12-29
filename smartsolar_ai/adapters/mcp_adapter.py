# -*- coding: utf-8 -*-
"""Adapter theo chuẩn MCP (Model Context Protocol).

Phơi bày CÙNG bộ tool đó dưới dạng MCP:
  - ``tools/list``: trả về danh sách tool kèm ``inputSchema``.
  - ``tools/call``: điều phối lời gọi tool.
Cũng chỉ đọc từ ``ToolRegistry.specs()`` — dùng chung một nguồn với OpenAIAdapter.

Điểm khác OpenAI: MCP bọc kết quả trong mảng ``content`` (kiểu 'text' chứa chuỗi
JSON của phong bì) và cờ ``isError``.
"""
from __future__ import annotations


_COMMON_PARAMETERS = frozenset({
    'start', 'end', 'a_start', 'a_end', 'b_start', 'b_end',
    'device_id', 'system_id', 'metric', 'metrics',
})
_TIME_PARAMETERS = frozenset({'start', 'end', 'a_start', 'a_end', 'b_start', 'b_end'})
_METRIC_PARAMETERS = frozenset({'metric', 'metrics'})
_TIME_GUIDANCE = (
    'Thời gian: now/now-7d/now-1y-3d/today/yesterday hoặc ISO giờ VN không offset; '
    'không tự trừ 7 giờ.'
)
_METRIC_GUIDANCE = 'Metric dùng key từ list_metrics; supported=false không kết luận số.'


def _without_descriptions(node):
    if isinstance(node, dict):
        return {key: _without_descriptions(value) for key, value in node.items()
                if key != 'description'}
    if isinstance(node, list):
        return [_without_descriptions(value) for value in node]
    return node


class MCPAdapter:
    def __init__(self, registry):
        self._registry = registry

    def list_tools(self) -> dict:
        """Kết quả cho lời gọi MCP 'tools/list', lược mô tả tham số trùng lặp."""
        tools = []
        for spec in self._registry.specs():
            schema = dict(spec['parameters'])
            properties = dict(schema.get('properties', {}))
            for name in _COMMON_PARAMETERS.intersection(properties):
                properties[name] = _without_descriptions(properties[name])
            schema['properties'] = properties

            guidance = []
            if _TIME_PARAMETERS.intersection(properties):
                guidance.append(_TIME_GUIDANCE)
            if _METRIC_PARAMETERS.intersection(properties):
                guidance.append(_METRIC_GUIDANCE)
            tools.append({
                'name': spec['name'],
                'description': ' '.join([spec['description']] + guidance),
                'inputSchema': schema,
            })
        return {'tools': tools}

    def call_tool(self, name: str, arguments: dict = None) -> dict:
        """Kết quả cho 'tools/call'. Nội dung là phong bì JSON đóng thành text.

        ``isError`` phản ánh cờ ``ok`` của phong bì để client MCP biết thành/bại.
        ``default=str`` phòng khi lỡ có kiểu chưa serialize được (vd datetime).
        """
        import json
        envelope = self._registry.execute(name, arguments or {})
        return {
            'content': [{
                'type': 'text',
                'text': json.dumps(envelope, ensure_ascii=False, default=str),
            }],
            'isError': not envelope.get('ok', False),
        }

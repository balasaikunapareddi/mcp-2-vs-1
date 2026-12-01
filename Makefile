PY := .venv/bin/python

.PHONY: demo setup compare agent test clean-servers

demo: setup compare agent

setup:
	$(PY) -m mcp_compare setup

compare:
	$(PY) -m mcp_compare compare

agent:
	$(PY) -m mcp_compare agent

test:
	$(PY) -m pytest tests -q

clean-servers:
	pkill -f "servers/v1/server.py" ; pkill -f "servers/v2/server.py" ; true

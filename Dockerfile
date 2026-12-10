FROM python:3.12-slim

RUN pip install --no-cache-dir dataverse-plugin-mcp

CMD ["python", "-m", "dataverse_plugins_server"]

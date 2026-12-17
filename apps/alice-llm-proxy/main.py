"""uvicorn entry point: `uvicorn main:app --port 4100`."""

from alice_llm_proxy.app import create_app

app = create_app()

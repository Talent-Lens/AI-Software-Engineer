"""
WebSocket Connection Manager and Stream Engine for LangGraph Execution Logs (TASK-FS1)
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from fastapi import WebSocket

logger = logging.getLogger("ai_engineer.api.websockets")


class ConnectionManager:
    """
    Manages active WebSocket connections for live LangGraph execution streaming.
    """

    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.append(websocket)
        logger.info("WebSocket client connected. Total active: %d", len(self.active_connections))
        await self.send_json(websocket, {
            "event": "connection_established",
            "message": "Connected to AI Software Engineer WebSockets Stream Engine",
            "timestamp": datetime.now().isoformat(),
        })

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            logger.info("WebSocket client disconnected. Total active: %d", len(self.active_connections))

    async def send_json(self, websocket: WebSocket, message: dict[str, Any]) -> None:
        try:
            await websocket.send_json(message)
        except Exception as e:
            logger.warning("Failed to send WebSocket message: %s", e)

    async def broadcast(self, message: dict[str, Any]) -> None:
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception as e:
                logger.warning("Error broadcasting to connection, removing: %s", e)
                self.disconnect(connection)


manager = ConnectionManager()


async def stream_pipeline_execution(websocket: WebSocket, filepath: str) -> dict[str, Any]:
    """
    Executes the LangGraph pipeline via shared state builder while streaming real
    node updates to the WebSocket client and cleaning up temp patch files.
    """
    from graph import app as pipeline_app, build_initial_state, _sanitize_final_state, _cleanup_temp_patch_dir

    async def emit(event_type: str, node: str | None = None, data: Any = None, message: str | None = None) -> None:
        payload = {
            "event": event_type,
            "node": node,
            "data": data,
            "message": message,
            "timestamp": datetime.now().isoformat(),
        }
        await manager.send_json(websocket, payload)

    await emit("pipeline_start", data={"filepath": filepath}, message=f"Starting analysis for {filepath}")

    initial_state = build_initial_state(filepath)
    final_state = dict(initial_state)

    try:
        chunks = await asyncio.to_thread(
            lambda: list(pipeline_app.stream(initial_state, config={"recursion_limit": 60}))
        )
        for chunk in chunks:
            for node_name, node_output in chunk.items():
                if isinstance(node_output, dict):
                    final_state.update(node_output)
                sanitized_output = dict(node_output) if isinstance(node_output, dict) else node_output
                if isinstance(sanitized_output, dict):
                    sanitized_output.pop("_temp_patch_dir", None)
                    sanitized_output.pop("patched_filepath", None)
                await emit("node_start", node=node_name, message=f"Running {node_name}")
                await emit("node_complete", node=node_name, data=sanitized_output)

        _sanitize_final_state(final_state)
        await emit("pipeline_complete", data=final_state, message="Analysis complete")
        return final_state

    except Exception as err:
        await emit("pipeline_error", message=f"Error executing pipeline: {err}")
        raise err
    finally:
        _cleanup_temp_patch_dir(final_state.get("_temp_patch_dir"))

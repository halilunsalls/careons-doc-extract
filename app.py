"""Authenticated OpenAI-compatible API with optional local document pipeline."""
import asyncio
import base64
import binascii
import hmac
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from pipeline import Gateway, GatewayError, parse_request, json_loads
from normalization import InvalidDocument, ConversionUnavailable, resolve_format


@asynccontextmanager
async def lifespan(app):
    key = os.getenv("DOC_EXTRACT_API_KEY","")
    if len(key)<24:
        raise RuntimeError("DOC_EXTRACT_API_KEY must contain at least 24 characters")
    app.state.key = key
    app.state.gateway = Gateway()
    app.state.lock = asyncio.Lock()
    app.state.max_bytes = int(os.getenv("MAX_FILE_BYTES","52428800"))
    app.state.max_request = ((app.state.max_bytes+2)//3)*4 + 2_000_000
    try:
        yield
    finally:
        app.state.gateway.close()


app = FastAPI(title="Document AI Gateway",version="4.0.0",lifespan=lifespan,
              docs_url=None,redoc_url=None,openapi_url=None)


@app.exception_handler(GatewayError)
async def gateway_error(request, exc):
    body = exc.body or {"error":{"message":exc.message,"type":exc.code,"param":None,"code":exc.code}}
    return JSONResponse(body,status_code=exc.status,headers={"Retry-After":"15"} if exc.status==503 else None)


def authorized(request):
    expected = "Bearer "+request.app.state.key
    if not hmac.compare_digest(request.headers.get("authorization","").encode(),expected.encode()):
        raise GatewayError(401,"Unauthorized","unauthorized")


@app.get("/health")
async def health(request: Request):
    authorized(request)
    ready = await run_in_threadpool(request.app.state.gateway.ready)
    return JSONResponse({"status":"ready" if ready else "not_ready"},status_code=200 if ready else 503)


@app.get("/v1/models")
async def models(request: Request):
    authorized(request)
    return await run_in_threadpool(request.app.state.gateway.models)


@app.post("/v1/chat/completions")
async def completions(request: Request):
    authorized(request)
    if request.headers.get("content-type","").partition(";")[0].strip().lower() != "application/json":
        raise GatewayError(415,"Expected application/json","unsupported_media_type")
    lock = request.app.state.lock
    if lock.locked():
        raise GatewayError(503,"Gateway busy; retry later","busy")
    async with lock:
        data = bytearray()
        async for chunk in request.stream():
            if len(data)+len(chunk)>request.app.state.max_request:
                raise GatewayError(413,"Request exceeds upload limit","request_too_large")
            data.extend(chunk)
        try:
            body = json_loads(data)
        except (ValueError,RecursionError):
            raise GatewayError(400,"Invalid JSON","invalid_request") from None
        gateway = request.app.state.gateway
        try:
            payload, raw, opts, budget, validator = parse_request(body,gateway.cfg)
            if raw is None:
                return await run_in_threadpool(gateway.complete,payload)
            extension = resolve_format(raw["content_type"],raw["file_name"])
            encoded = raw["content"]
            if len(encoded)>((request.app.state.max_bytes+2)//3)*4:
                raise GatewayError(413,"Document exceeds upload limit","request_too_large")
            try:
                file_bytes = base64.b64decode(encoded,validate=True)
            except (ValueError,binascii.Error):
                raise GatewayError(400,"Document content must be raw base64","invalid_document") from None
            if len(file_bytes)>request.app.state.max_bytes:
                raise GatewayError(413,"Document exceeds upload limit","request_too_large")
            return await run_in_threadpool(gateway.complete,payload,file_bytes,extension,opts,budget,validator)
        except GatewayError:
            raise
        except ConversionUnavailable as exc:
            raise GatewayError(503,str(exc),"conversion_unavailable") from None
        except InvalidDocument as exc:
            raise GatewayError(422,str(exc),"invalid_document") from None
        except Exception:
            # Never log request content, response content or document bytes.
            raise GatewayError(500,"Gateway processing failed","internal_error") from None

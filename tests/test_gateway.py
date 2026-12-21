import base64
import json
import os
import re
import unittest
from unittest.mock import patch
import httpx
import pymupdf
from fastapi.testclient import TestClient
from pipeline import Gateway, Config
from app import app

KEY = "synthetic-test-secret-123456789"
AUTH = {"Authorization":"Bearer "+KEY}
MODEL = "synthetic/model"

def sample_pdf(n):
    with pymupdf.open() as doc:
        for i in range(n):
            p=doc.new_page(width=200,height=200)
            p.insert_text((15,25),f"Synthetic page {i+1}")
        return doc.tobytes()

def doc_obj(n=1):
    return {"file_name":"example.pdf","content_type":"application/pdf","content":base64.b64encode(sample_pdf(n)).decode()}

def request(**kwargs):
    return {"model":MODEL,"messages":[{"role":"system","content":"First instruction"}],
            "response_format":{"type":"json_object"},"max_tokens":128,**kwargs}

def batched(n=5,**kwargs):
    return request(document=doc_obj(n),document_processing={"mode":"batched","page_prompt":"Continuation instruction",**kwargs})

class FakeVLM:
    def __init__(self):
        self.calls=[]
        self.fail_batch=False
        self.fail_all=False
        self.bad_once=False
        self.review_once=False
    def __call__(self,req):
        if req.url.path.endswith("/models"):
            return httpx.Response(200,json={"data":[{"id":MODEL}]})
        payload=json.loads(req.content)
        self.calls.append(payload)
        if payload["model"]!=MODEL:
            return httpx.Response(404,json={"error":{"message":"The model does not exist","type":"NotFoundError","code":404}})
        msg=payload["messages"][-1]["content"]
        if isinstance(msg,str):
            obj={"normal":True}
        else:
            nums=[int(x) for x in re.findall(r"PAGE (\d+) — native text", "\n".join(p.get("text","") for p in msg))]
            if self.fail_batch and len(nums)>1:
                return httpx.Response(400,json={"error":{"message":"maximum context length exceeded"}})
            if self.fail_all or self.bad_once:
                nums=[]
                self.bad_once=False
            pages=[{"page_number":i,"value":f"page {i}","needs_review":self.review_once} for i in nums]
            self.review_once=False
            obj={"pages":pages}
            if payload["messages"][0]["content"]=="First instruction":
                obj["title"]="Synthetic"
        return httpx.Response(200,json={"id":"chatcmpl-test","object":"chat.completion","model":MODEL,
            "choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":json.dumps(obj)}}],
            "usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120}})

class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.fake=FakeVLM()
        self.upstream=httpx.Client(transport=httpx.MockTransport(self.fake))
        self.gateway=Gateway(Config(max_pages=2,target_tokens=24000),self.upstream)
        self.env=patch.dict(os.environ,{"DOC_EXTRACT_API_KEY":KEY})
        self.env.start()
        self.patch=patch("app.Gateway",return_value=self.gateway)
        self.patch.start()
        self.test=TestClient(app)
        self.test.__enter__()
        self.addCleanup(self.upstream.close)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.test.__exit__,None,None,None)
    def post(self,body):
        return self.test.post("/v1/chat/completions",headers=AUTH,json=body)
    def test_no_document(self):
        r=self.post(request(temperature=0.1))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(json.loads(r.json()["choices"][0]["message"]["content"]),{"normal":True})
        self.assertNotIn("document",self.fake.calls[0])
        self.assertEqual(self.fake.calls[0]["temperature"],0.1)
    def test_model_error(self):
        for data in ({}, {"document":doc_obj()}):
            r=self.post(request(model="not-loaded",**data))
            self.assertEqual(r.status_code,404,r.text)
            self.assertEqual(r.json()["error"]["message"],"The model does not exist")
    def test_health_auth_models(self):
        self.assertEqual(self.test.get("/health").status_code,401)
        self.assertEqual(self.test.get("/health",headers=AUTH).json()["status"],"ready")
        self.assertEqual(self.test.get("/v1/models",headers=AUTH).json()["data"][0]["id"],MODEL)
    def test_single(self):
        r=self.post(request(document=doc_obj(2)))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["document_processing"]["total_pages"],2)
        self.assertEqual(len(self.fake.calls),1)
        self.assertEqual(self.post(request(document=doc_obj(3))).status_code,422)
    def test_batch_metadata_once(self):
        r=self.post(batched())
        self.assertEqual(r.status_code,200,r.text)
        b=r.json()
        obj=json.loads(b["choices"][0]["message"]["content"])
        self.assertEqual(obj["title"],"Synthetic")
        self.assertEqual([p["page_number"] for p in obj["pages"]],list(range(1,6)))
        self.assertEqual([c["messages"][0]["content"] for c in self.fake.calls],["First instruction","Continuation instruction","Continuation instruction"])
        self.assertEqual(b["usage"]["total_tokens"],360)
    def test_split_context(self):
        self.fake.fail_batch=True
        r=self.post(batched(4))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["document_processing"]["processed_pages"],4)
    def test_single_page_retry(self):
        self.fake.bad_once=True
        r=self.post(batched(1))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["document_processing"]["retried_pages"],[1])
        self.assertEqual(r.json()["usage"]["total_tokens"],240)
    def test_incomplete_fails(self):
        self.fake.fail_all=True
        r=self.post(batched(3))
        self.assertEqual(r.status_code,422,r.text)
        self.assertNotIn("choices",r.json())
    def test_optional_review_retry(self):
        self.fake.review_once=True
        r=self.post(batched(1,review_key="needs_review"))
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["document_processing"]["retried_pages"],[1])
    def test_json_schema(self):
        full={"type":"json_schema","json_schema":{"name":"first","schema":{"type":"object","required":["title","pages"],"properties":{"title":{"type":"string"},"pages":{"type":"array"}}}}}
        page={"type":"json_schema","json_schema":{"name":"page","schema":{"type":"object","required":["pages"],"additionalProperties":False,"properties":{"pages":{"type":"array"}}}}}
        r=self.post(batched(4,page_response_format=page)|{"response_format":full})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.fake.calls[1]["response_format"],page)
    def test_invalid_inputs(self):
        cases=[request(stream=True),request(max_tokens=99999),request(document={"content":"bad"}),
               request(document=doc_obj()|{"content":"@!"}),request(document_processing={"mode":"batched"}),
               request(document=doc_obj(),document_processing={"mode":"batched"}),
               request(messages=[{"role":"user","content":[{"type":"image_url","image_url":{"url":"http://example.test"}}]}]),
               request(response_format={"type":"json_schema","json_schema":{"name":"bad","schema":{"$ref":"https://example.test/schema"}}})]
        for body in cases:
            self.assertEqual(self.post(body).status_code,400,body.keys())

if __name__=="__main__":
    unittest.main()

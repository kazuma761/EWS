"""A stand-in for llama-server: answers after a pause, with as many slots as the real one."""
import asyncio
import json
import re
import sys

import uvicorn
from fastapi import FastAPI, Request

app = FastAPI()
app.state.pause, app.state.calls, app.state.busy, app.state.most, app.state.answers, app.state.asked = 0.0, 0, 0, 0, [], []
slots = asyncio.Semaphore(4)


def bill(text: str) -> dict:
    find = lambda pattern: (re.search(pattern, text) or [None, ""])[1]
    lines = [dict(zip(("Description", "HSNSAC", "Qty", "UnitPrice", "Amount"), m)) for m in re.findall(r"^\* (.+?) \| (.*?) \| (.*?) \| (.*?) \| (.*?)\s*$", text, re.M)]
    return {
        "kind": "invoice", "VendorName": find(r"Seller: (.+?)\s*$" if "\n" not in text else r"Seller: ([^\r\n]+)"), "VendorGST": find(r"Seller GSTIN: (\w+)"),
        "InvoiceId": find(r"Invoice No: (\S+)"), "InvoiceDate": find(r"Date: ([^\r\n]+)"), "CustomerName": find(r"Buyer: ([^\r\n]+)"),
        "CustomerGST": find(r"Buyer GSTIN: (\w+)"), "Items": lines, "TaxableValue": find(r"Taxable: (\S+)"), "CGSTAmount": find(r"CGST: (\S+)"),
        "SGSTAmount": find(r"SGST: (\S+)"), "InvoiceTotal": find(r"Total: (\S+)"), "TotalInWords": find(r"In words: ([^\r\n]+)"), "unsure": [],
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/v1/models")
async def models():
    return {"data": [{"id": "gemma4:12b"}]}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    content = body["messages"][1]["content"]
    text = content if isinstance(content, str) else content[-1]["text"]
    s = app.state
    async with slots:
        s.calls, s.busy = s.calls + 1, s.busy + 1
        s.most = max(s.most, s.busy)
        s.asked.append(text)
        await asyncio.sleep(s.pause)
        s.busy -= 1
    answer = s.answers.pop(0) if s.answers else {"documents": [bill(text)]}
    return {"choices": [{"message": {"content": json.dumps(answer) if not isinstance(answer, str) else answer}, "finish_reason": "stop"}]}


if __name__ == "__main__":
    app.state.pause = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")

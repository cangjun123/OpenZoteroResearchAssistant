import os
import json
import re
import tempfile
import traceback
import zipfile
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any
import logging
import asyncio
import threading
import uuid

import requests
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

# 导入Zotero模块
from zotero_local_module import ZoteroLocalModule
from paper_index import load_or_build_index
from llm_client import load_llm_config, save_llm_config
from agents_pipeline import run_agents, load_agents_config, list_agent_schemes

app = FastAPI(title="PDF Parser API")

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8001").rstrip("/")
JOB_TTL_HOURS = int(os.getenv("JOB_TTL_HOURS", "6"))

# 静态文件服务 - 提供图片访问
app.mount("/images", StaticFiles(directory="papers"), name="images")

# CORS配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class PDFParser:
    """PDF解析器，通过外部API处理PDF"""

    def __init__(self, base_dir: str = "papers", api_server: str = ""):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.api_server = (api_server or os.getenv("MINERU_API_URL", "")).rstrip("/")

    def _create_paper_dir(self, paper_id: str) -> Path:
        """创建论文目录"""
        paper_dir = self.base_dir / paper_id
        paper_dir.mkdir(exist_ok=True)
        (paper_dir / "images").mkdir(exist_ok=True)
        return paper_dir

    def _save_metadata(self, paper_dir: Path, filename: str, title: str):
        """保存元数据"""
        metadata = {
            "filename": filename,
            "title": title,
            "processed_at": datetime.now().isoformat(),
            "last_modified": datetime.now().isoformat()
        }
        with open(paper_dir / "metadata.json", 'w', encoding='utf-8') as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)

    async def parse_pdf(self, pdf_path: str) -> Optional[Dict[str, Any]]:
        """解析PDF文件"""
        try:
            if not self.api_server:
                raise ValueError("MINERU_API_URL 未配置，请设置你自己的 MinerU 服务地址。")
            paper_id = Path(pdf_path).stem
            paper_dir = self._create_paper_dir(paper_id)

            # 调用外部API
            with open(pdf_path, 'rb') as f:
                files = [("files", (paper_id + ".pdf", f, "application/pdf"))]
                data = {
                    "backend": "pipeline",
                    "return_md": "true",
                    "return_images": "true",
                    "return_content_list": "false",
                    "response_format_zip": "true",
                }

                response = requests.post(f"{self.api_server}/file_parse", files=files, data=data)

                if response.status_code != 200:
                    return None

                # 保存并解压返回的ZIP文件
                zip_path = paper_dir / "result.zip"
                with open(zip_path, 'wb') as zip_file:
                    zip_file.write(response.content)

                markdown_content = self._extract_zip_content(zip_path, paper_dir)
                zip_path.unlink()

                if not markdown_content:
                    return None

                # 保存结果
                result = {
                    "format": "markdown",
                    "markdown": markdown_content,
                    "sections": [{"title": "完整内容", "level": 0, "text": markdown_content}]
                }

                with open(paper_dir / "content.json", 'w', encoding='utf-8') as f:
                    json.dump(result, f, ensure_ascii=False, indent=2)

                title = result["sections"][0]["title"]
                self._save_metadata(paper_dir, Path(pdf_path).name, title)
                load_or_build_index(paper_dir, markdown_content, force=True)

                return result

        except Exception as e:
            traceback.print_exc()
            return None

    def _extract_zip_content(self, zip_path: Path, paper_dir: Path) -> Optional[str]:
        """从ZIP文件中提取markdown内容和图片"""
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                    zip_ref.extractall(temp_dir)

                # 查找markdown文件
                markdown_file = None
                for root, dirs, files in os.walk(temp_dir):
                    for file in files:
                        if file.endswith('.md'):
                            markdown_file = Path(root) / file
                            break
                    if markdown_file:
                        break

                if not markdown_file:
                    return None

                # 读取markdown内容
                with open(markdown_file, 'r', encoding='utf-8') as f:
                    markdown_content = f.read()

                # 复制图片文件
                images_dir = paper_dir / "images"
                for root, dirs, files in os.walk(temp_dir):
                    for file in files:
                        if file.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.bmp')):
                            src_path = Path(root) / file
                            dst_path = images_dir / file
                            shutil.copy2(src_path, dst_path)

                # 保存markdown文件
                with open(paper_dir / "content.md", 'w', encoding='utf-8') as f:
                    f.write(markdown_content)

                return markdown_content

        except Exception as e:
            traceback.print_exc()
            return None

# 全局实例
pdf_parser = PDFParser()

# Zotero模块实例
zotero_module: Optional[ZoteroLocalModule] = None

# 配置文件路径
CONFIG_FILE = Path("config/zotero_config.json")
LLM_CONFIG_FILE = Path("config/llm_config.json")

jobs: Dict[str, Dict[str, Any]] = {}
jobs_lock = threading.Lock()

def _now_iso() -> str:
    return datetime.utcnow().isoformat() + "Z"

def _cleanup_jobs() -> None:
    if JOB_TTL_HOURS <= 0:
        return
    cutoff = datetime.utcnow().timestamp() - (JOB_TTL_HOURS * 3600)
    with jobs_lock:
        for job_id, job in list(jobs.items()):
            if job.get("_updated_ts", 0) < cutoff:
                jobs.pop(job_id, None)

def _create_job(job_type: str, meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    _cleanup_jobs()
    job_id = uuid.uuid4().hex
    now = datetime.utcnow()
    job = {
        "job_id": job_id,
        "type": job_type,
        "status": "queued",
        "progress": 0,
        "message": "Queued",
        "meta": meta or {},
        "created_at": now.isoformat() + "Z",
        "updated_at": now.isoformat() + "Z",
        "_updated_ts": now.timestamp(),
    }
    with jobs_lock:
        jobs[job_id] = job
    return job

def _update_job(job_id: str, **updates: Any) -> None:
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_iso()
        job["_updated_ts"] = datetime.utcnow().timestamp()

def _get_job(job_id: str) -> Optional[Dict[str, Any]]:
    _cleanup_jobs()
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return None
        return dict(job)

def _public_job(job: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in job.items() if not k.startswith("_")}

def _run_parse_job(job_id: str, temp_path: Path, original_filename: str) -> None:
    try:
        _update_job(job_id, status="running", progress=10, message="Preparing file")
        _update_job(job_id, progress=30, message="Parsing PDF")
        result = asyncio.run(pdf_parser.parse_pdf(str(temp_path)))
        if result is None:
            _update_job(job_id, status="error", progress=100, message="PDF parsing failed")
            return
        file_id = Path(original_filename).stem
        _update_job(job_id, progress=90, message="Finalizing output")
        _update_job(
            job_id,
            status="success",
            progress=100,
            message="Completed",
            result={"file_id": file_id},
        )
    except Exception as exc:
        _update_job(job_id, status="error", progress=100, message=f"Parse failed: {exc}")
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except Exception:
                pass

def _run_analyze_job(job_id: str, payload: Dict[str, Any]) -> None:
    try:
        _update_job(job_id, status="running", progress=10, message="Loading inputs")
        req = AgentAnalyzeRequest(**payload)
        paper_dir = pdf_parser.base_dir / req.file_id
        if not paper_dir.exists():
            _update_job(job_id, status="error", progress=100, message="File not found")
            return
        config = load_agents_config()
        scheme_id = req.scheme_id or config.get("default_scheme") or "reading"
        llm_config = load_llm_config(LLM_CONFIG_FILE)
        _update_job(job_id, progress=30, message="Running agents")
        run_agents(
            paper_dir=paper_dir,
            scheme_id=scheme_id,
            inputs={
                "my_method": req.my_method,
                "lang": req.lang,
                "citation_style": req.citation_style,
                "options": req.options,
            },
            llm_config=llm_config,
            force=req.force,
        )
        _update_job(job_id, progress=90, message="Saving results")
        _update_job(
            job_id,
            status="success",
            progress=100,
            message="Completed",
            result={"file_id": req.file_id, "scheme_id": scheme_id},
        )
    except Exception as exc:
        _update_job(job_id, status="error", progress=100, message=f"Analysis failed: {exc}")

def _run_zotero_parse_job(job_id: str, item_key: str) -> None:
    try:
        _update_job(job_id, status="running", progress=10, message="Loading Zotero item")
        payload = asyncio.run(_parse_zotero_item(item_key))
        file_id = payload.get("file_id")
        _update_job(job_id, progress=90, message="Finalizing output")
        _update_job(
            job_id,
            status="success",
            progress=100,
            message="Completed",
            result={"file_id": file_id},
        )
    except HTTPException as exc:
        _update_job(job_id, status="error", progress=100, message=str(exc.detail))
    except Exception as exc:
        _update_job(job_id, status="error", progress=100, message=f"Zotero parse failed: {exc}")


def load_zotero_config() -> Dict[str, Any]:
    """加载Zotero配置"""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logging.error(f"Failed to load zotero config: {e}")

    # 默认配置
    return {
        "storage_root": "",
        "cache_path": "cache/zotero_cacheA.json",
        "page_size": 3000
    }

def save_zotero_config(config: Dict[str, Any]):
    """保存Zotero配置"""
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Failed to save zotero config: {e}")

def get_zotero_module() -> Optional[ZoteroLocalModule]:
    """获取Zotero模块实例"""
    global zotero_module
    if zotero_module is None:
        config = load_zotero_config()
        if config.get("storage_root"):
            try:
                zotero_module = ZoteroLocalModule(
                    cache_path=config["cache_path"],
                    page_size=config["page_size"],
                    storage_root=config["storage_root"]
                )
                # 立即加载缓存到内存
                zotero_module.load_or_refresh()
                logging.info(f"Zotero模块初始化成功，加载了 {len(zotero_module.items)} 条文献")
            except Exception as e:
                logging.error(f"Failed to initialize zotero module: {e}")
                zotero_module = None
    return zotero_module

class AgentAnalyzeRequest(BaseModel):
    file_id: str
    scheme_id: str = ""
    my_method: str = ""
    lang: str = "en"
    citation_style: str = "cite"
    options: Dict[str, Any] = Field(default_factory=dict)
    force: bool = False

@app.get("/llm/config")
async def get_llm_config():
    """Get LLM config"""
    return load_llm_config(LLM_CONFIG_FILE)

@app.post("/llm/config")
async def update_llm_config(config: Dict[str, Any]):
    """Update LLM config"""
    saved = save_llm_config(LLM_CONFIG_FILE, config)
    return {
        "status": "success",
        "message": "LLM config updated",
        "config": saved
    }

@app.post("/parse-pdf/")
async def parse_pdf(file: UploadFile = File(...)):
    """PDF解析接口"""
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="只接受PDF文件")

    temp_path = pdf_parser.base_dir / file.filename
    try:
        content = await file.read()
        with open(temp_path, "wb") as f:
            f.write(content)

        result = await pdf_parser.parse_pdf(str(temp_path))

        if result is None:
            raise HTTPException(status_code=500, detail="PDF解析失败")

        return JSONResponse(content={
            "status": "success",
            "message": "PDF解析成功",
            "data": result,
            "file_id": Path(file.filename).stem
        })

    finally:
        if temp_path.exists():
            temp_path.unlink()

@app.post("/jobs/parse")
async def create_parse_job(file: UploadFile = File(...)):
    """Create a background parse job"""
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")

    job = _create_job("parse", {"filename": file.filename})
    temp_path = pdf_parser.base_dir / file.filename
    try:
        content = await file.read()
        with open(temp_path, "wb") as f:
            f.write(content)
    except Exception as exc:
        _update_job(
            job["job_id"],
            status="error",
            progress=100,
            message=f"Failed to save upload: {exc}",
        )
        raise HTTPException(status_code=500, detail="Failed to save upload")

    thread = threading.Thread(
        target=_run_parse_job,
        args=(job["job_id"], temp_path, file.filename),
        daemon=True,
    )
    thread.start()
    return _public_job(job)

@app.post("/jobs/analyze")
async def create_analyze_job(req: AgentAnalyzeRequest):
    """Create a background analysis job"""
    paper_dir = pdf_parser.base_dir / req.file_id
    if not paper_dir.exists():
        raise HTTPException(status_code=404, detail="File not found")

    config = load_agents_config()
    scheme_id = req.scheme_id or config.get("default_scheme") or "reading"
    job = _create_job("analyze", {"file_id": req.file_id, "scheme_id": scheme_id})
    payload = req.dict()
    thread = threading.Thread(
        target=_run_analyze_job,
        args=(job["job_id"], payload),
        daemon=True,
    )
    thread.start()
    return _public_job(job)

@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    """Get job status"""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return _public_job(job)


@app.get("/local-files")
async def get_local_files():
    """获取本地文件列表"""
    try:
        files = []
        for paper_dir in pdf_parser.base_dir.iterdir():
            if paper_dir.is_dir() and (paper_dir / "metadata.json").exists():
                with open(paper_dir / "metadata.json", 'r', encoding='utf-8') as f:
                    metadata = json.load(f)
                    files.append({
                        "id": paper_dir.name,
                        "filename": metadata["filename"],
                        "title": metadata["title"],
                        "processed_at": metadata["processed_at"],
                        "last_modified": metadata.get("last_modified", metadata["processed_at"])
                    })
        return JSONResponse(content=sorted(files, key=lambda x: x['last_modified'], reverse=True))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取文件列表失败: {str(e)}")

@app.get("/local-files/{file_id}")
async def get_local_file(file_id: str):
    """获取文件内容"""
    try:
        paper_dir = pdf_parser.base_dir / file_id
        if not paper_dir.exists():
            raise HTTPException(status_code=404, detail="文件不存在")

        # 优先读取markdown文件
        markdown_file = paper_dir / "content.md"
        if markdown_file.exists():
            with open(markdown_file, 'r', encoding='utf-8') as f:
                markdown_content = f.read()

            # 转换图片路径
            image_pattern = r'!\[([^\]]*)\]\(images/([^)]+)\)'
            replacement = f"![\\1]({PUBLIC_BASE_URL}/images/{file_id}/images/\\2)"
            markdown_content = re.sub(image_pattern, replacement, markdown_content)

            return JSONResponse(content={
                "data": {
                    "format": "markdown",
                    "markdown": markdown_content,
                    "file_id": file_id,
                    "sections": [{"title": "完整内容", "level": 0, "text": markdown_content}]
                }
            })

        # 降级到JSON文件
        content_file = paper_dir / "content.json"
        if content_file.exists():
            with open(content_file, 'r', encoding='utf-8') as f:
                content = json.load(f)
                return JSONResponse(content={"data": content})

        return JSONResponse(content={"data": {"sections": []}})

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"获取文件内容失败: {str(e)}")

@app.post("/agents/analyze")
async def analyze_agents(req: AgentAnalyzeRequest):
    """Run multi-agent analysis"""
    paper_dir = pdf_parser.base_dir / req.file_id
    if not paper_dir.exists():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        config = load_agents_config()
        scheme_id = req.scheme_id or config.get("default_scheme") or "reading"
        llm_config = load_llm_config(LLM_CONFIG_FILE)
        result = run_agents(
            paper_dir=paper_dir,
            scheme_id=scheme_id,
            inputs={
                "my_method": req.my_method,
                "lang": req.lang,
                "citation_style": req.citation_style,
                "options": req.options,
            },
            llm_config=llm_config,
            force=req.force,
        )
        return {"status": "success", "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")

@app.get("/agents/schemes")
async def get_agent_schemes():
    """List available agent schemes"""
    return list_agent_schemes(load_agents_config())

@app.get("/agents/results/{file_id}")
async def get_agent_results(file_id: str, scheme_id: Optional[str] = None):
    """Get multi-agent results"""
    config = load_agents_config()
    scheme = scheme_id or config.get("default_scheme") or "reading"
    analysis_dir = pdf_parser.base_dir / file_id / "analysis"
    analysis_path = analysis_dir / f"{scheme}.json"
    legacy_path = analysis_dir / "analysis.json"
    if not analysis_path.exists():
        if scheme == (config.get("default_scheme") or "reading") and legacy_path.exists():
            analysis_path = legacy_path
        else:
            raise HTTPException(status_code=404, detail="Analysis not found")
    try:
        with open(analysis_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {"status": "success", "data": data}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load analysis: {str(e)}")

@app.get("/health")
async def health_check():
    """健康检查"""
    return {"status": "healthy"}

# ==================== Zotero API端点 ====================

@app.get("/zotero/check")
async def check_zotero_connection():
    """检查Zotero连接"""
    try:
        mod = get_zotero_module()
        if mod is None:
            return {
                "status": "error",
                "message": "Zotero模块未配置，请先设置storage_root"
            }

        # 尝试访问Zotero本地API
        import requests
        response = requests.get("http://localhost:23119/api/users/0/items?limit=1", timeout=5)

        if response.status_code == 200:
            return {
                "status": "connected",
                "message": "Zotero连接正常"
            }
        else:
            return {
                "status": "error",
                "message": f"Zotero API返回状态码: {response.status_code}"
            }

    except requests.exceptions.ConnectionError:
        return {
            "status": "error",
            "message": "无法连接到Zotero本地API，请确保Zotero正在运行并启用了本地API"
        }
    except Exception as e:
        return {
            "status": "error",
            "message": f"检查连接时出错: {str(e)}"
        }

@app.get("/zotero/config")
async def get_zotero_config():
    """获取Zotero配置"""
    return load_zotero_config()

@app.post("/zotero/config")
async def update_zotero_config(config: Dict[str, Any]):
    """更新Zotero配置"""
    save_zotero_config(config)

    # 重新初始化Zotero模块
    global zotero_module
    zotero_module = None

    return {
        "status": "success",
        "message": "配置已更新",
        "config": load_zotero_config()
    }

@app.post("/zotero/refresh")
async def refresh_zotero_cache():
    """刷新Zotero缓存"""
    mod = get_zotero_module()
    if mod is None:
        raise HTTPException(status_code=400, detail="Zotero模块未配置")

    try:
        meta = mod.refresh()
        return {
            "status": "success",
            "message": "缓存刷新成功",
            "meta": {
                "created_at": meta.created_at,
                "raw_count_top": meta.raw_count_top,
                "normalized_count": meta.normalized_count
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"刷新缓存失败: {str(e)}")

@app.get("/zotero/search")
async def search_zotero_items(q: str = "", limit: int = 20):
    """搜索Zotero文献"""
    if not q or len(q.strip()) < 2:
        return []

    mod = get_zotero_module()
    if mod is None:
        raise HTTPException(status_code=400, detail="Zotero模块未配置")

    try:
        # 缓存应该在模块初始化时已经加载
        if not mod.items:
            raise HTTPException(status_code=500, detail="Zotero缓存未正确加载")

        # 搜索
        hits = mod.search_and(q.strip(), limit=limit)

        # 格式化结果 - 先不检查PDF附件状态以提高速度
        results = []
        for item in hits:
            result = {
                "key": item.get("key"),
                "title": item.get("title", ""),
                "creators": item.get("creators", []),
                "date": item.get("date", ""),
                "publicationTitle": item.get("publicationTitle", ""),
                "doi": item.get("doi", ""),
                "abstract": item.get("abstract", ""),
                "has_pdf": None,  # 延迟检查，用户点击解析时再检查
                "pdf_count": None
            }
            results.append(result)

        return results

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"搜索失败: {str(e)}")

async def _parse_zotero_item(item_key: str) -> Dict[str, Any]:
    mod = get_zotero_module()
    if mod is None:
        raise HTTPException(status_code=400, detail="Zotero module not configured")

    # Ensure cache is loaded
    if not mod.items:
        mod.load_or_refresh()

    # Fetch PDF attachment
    pdf_attachments = mod.list_pdf_attachments(item_key)
    if not pdf_attachments:
        raise HTTPException(status_code=404, detail="No PDF attachments found")

    attachment = pdf_attachments[0]
    att_key = attachment.get("att_key")
    if not att_key:
        raise HTTPException(status_code=404, detail="PDF attachment key not found")

    pdf_path = mod.get_pdf_source_path(att_key)
    if pdf_path is None or not pdf_path.exists():
        try:
            pdf_path = mod.export_attachment_pdf(
                att_key,
                out_dir=pdf_parser.base_dir / "temp_zotero",
                filename=f"{item_key}.pdf",
                overwrite=True
            )
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"PDF file not found or inaccessible: {str(e)}")

    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail=f"Exported PDF file does not exist: {pdf_path}")

    paper_id = f"zotero_{item_key}"
    temp_pdf_path = pdf_parser.base_dir / f"{paper_id}.pdf"
    try:
        shutil.copy2(pdf_path, temp_pdf_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to copy PDF file: {str(e)}")

    try:
        result = await pdf_parser.parse_pdf(str(temp_pdf_path))
        if result is None:
            raise HTTPException(status_code=500, detail="PDF parse failed")

        item = mod.get_by_key(item_key)
        if item:
            paper_dir = pdf_parser.base_dir / paper_id
            metadata_path = paper_dir / "metadata.json"

            if metadata_path.exists():
                with open(metadata_path, 'r', encoding='utf-8') as f:
                    metadata = json.load(f)

                metadata.update({
                    "zotero_key": item_key,
                    "zotero_attachment_key": att_key,
                    "zotero_title": item.get("title", ""),
                    "zotero_creators": item.get("creators", []),
                    "zotero_date": item.get("date", ""),
                    "zotero_doi": item.get("doi", ""),
                    "zotero_publicationTitle": item.get("publicationTitle", ""),
                    "zotero_item_type": item.get("itemType", "")
                })

                with open(metadata_path, 'w', encoding='utf-8') as f:
                    json.dump(metadata, f, ensure_ascii=False, indent=2)

        return {
            "data": result,
            "file_id": paper_id
        }

    finally:
        if temp_pdf_path.exists():
            temp_pdf_path.unlink()


@app.post("/jobs/zotero/parse/{item_key}")
async def create_zotero_parse_job(item_key: str):
    """Create a background Zotero parse job"""
    mod = get_zotero_module()
    if mod is None:
        raise HTTPException(status_code=400, detail="Zotero module not configured")

    job = _create_job("zotero_parse", {"item_key": item_key})
    thread = threading.Thread(
        target=_run_zotero_parse_job,
        args=(job["job_id"], item_key),
        daemon=True,
    )
    thread.start()
    return _public_job(job)


@app.post("/zotero/parse/{item_key}")
async def parse_zotero_pdf(item_key: str):
    """Parse Zotero PDF"""
    try:
        payload = await _parse_zotero_item(item_key)
        return JSONResponse(content={
            "status": "success",
            "message": "Zotero PDF parsed successfully",
            **payload
        })
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Zotero PDF parse failed: {str(e)}")

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001)

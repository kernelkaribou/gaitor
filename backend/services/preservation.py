"""Capture upstream source material separately from editable catalog metadata."""
import asyncio
import hashlib
import ipaddress
import json
from io import BytesIO
import re
import socket
import shutil
import uuid
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urljoin

import httpx
from PIL import Image

from .. import config
from ..utils import get_now, to_iso, safe_resolve, sanitize_filename
from . import metadata
from .descriptions import _prose

MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_PREVIEWS = 20


def validate_public_url(url: str) -> None:
    parsed = urlsplit(url)
    hostname = parsed.hostname or ''
    allowed = ('civitai.com', 'huggingface.co', 'hf.co', 'github.com', 'githubusercontent.com',
               'xethub.hf.co')
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
            or not any(hostname == host or hostname.endswith('.' + host) for host in allowed)):
        raise ValueError('External source host is not supported for automatic capture')
    addresses = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError('Source URL does not resolve to public internet addresses')


async def fetch_document(url: str, provider: str | None = None) -> bytes:
    """Bound streamed bytes and validate every redirect; never forward credentials."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(15, read=30), follow_redirects=False) as client:
        for _ in range(8):
            await asyncio.to_thread(validate_public_url, url)
            hostname = urlsplit(url).hostname
            headers = {}
            if provider == 'huggingface' and hostname == 'huggingface.co' and config.HUGGINGFACE_TOKEN:
                headers['Authorization'] = 'Bearer ' + config.HUGGINGFACE_TOKEN
            elif provider == 'civitai' and hostname == 'civitai.com' and config.CIVITAI_API_KEY:
                headers['Authorization'] = 'Bearer ' + config.CIVITAI_API_KEY
            async with client.stream('GET', url, headers=headers) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers['location'])
                    continue
                response.raise_for_status()
                if int(response.headers.get('content-length', 0)) > MAX_DOCUMENT_BYTES:
                    raise ValueError('Supporting file exceeds the 32 MiB capture limit')
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_DOCUMENT_BYTES:
                        raise ValueError('Supporting file exceeds the 32 MiB capture limit')
                return bytes(data)
    raise ValueError('Too many source redirects')


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            href = dict(attrs).get('href', '')
            self.active = [href, '']
            if urlsplit(href).path.lower().endswith('.json'):
                self.urls.append(href)


    def handle_data(self, data):
        if self.active:
            self.active[1] += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.active:
            if 'workflow' in self.active[1].lower():
                self.urls.append(self.active[0])
            self.active = None


def civitai_usage(model: dict, version: dict) -> dict:
    words = [word for word in (version.get('trainedWords') or []) if isinstance(word, str) and word.strip()]
    guidance = '\n\n'.join(filter(None, [version.get('description'), model.get('description')]))
    plain = _prose(guidance)
    activation_guidance = _prose(version.get('description') or '')
    if not activation_guidance and len(model.get('modelVersions') or []) == 1:
        activation_guidance = _prose(model.get('description') or '')
    explicit = re.search(r'\bno trigger(?: words?)?s? (?:is |are )?(?:needed|required|necessary)\b', activation_guidance, re.I)
    activation = {'status': 'published' if words else 'explicit-none' if explicit else 'not-published',
                  'trigger_words': words, 'prompt_prefixes': [],
                  'evidence': explicit.group(0) if explicit and not words else None}
    # Retain settings as the author/API supplied them; do not invent defaults.
    recommended = {key: version[key] for key in ('recommendedSettings', 'settings', 'strength', 'clipSkip')
                   if version.get(key) is not None}
    strength = re.findall(r'(?:lora\s+)?(?:strength|weight)\s*(?:[:=]|of|between)?\s*(-?\d+(?:\.\d+)?(?:\s*[-–]\s*\d+(?:\.\d+)?)?)', plain, re.I)
    if strength:
        recommended['author_strength_statements'] = strength
    prefix = re.findall(r'(?:prompt prefix|prefix)\s*:\s*([^\n]+)', plain, re.I)
    activation['prompt_prefixes'] = prefix
    training = version.get('trainingDetails')
    return {'base_family': version.get('baseModel'), 'activation': activation,
            'recommended': recommended, 'author_guidance': plain,
            'training': {'status': 'published' if training else 'not-published',
                         'details': training, 'training_status': version.get('trainingStatus')}}


def _hf_kind(filename: str) -> str | None:
    name = Path(filename).name.lower()
    if name.startswith(('readme', 'modelcard', 'model_card')):
        return 'description'
    if name.startswith(('license', 'licence', 'copying', 'notice')):
        return 'license'
    if name.endswith('.index.json'):
        return 'shard-index'
    if 'chat_template' in name or name.endswith(('.jinja', '.jinja2')):
        return 'chat-template'
    if name.startswith(('tokenizer', 'vocab', 'merges', 'special_tokens', 'added_tokens', 'spiece', 'sentencepiece')):
        return 'tokenizer'
    if name.endswith(('.json', '.yaml', '.yml')) and 'config' in name:
        return 'config'
    if name.endswith('.json') and 'workflow' in filename.lower():
        return 'workflow'
    return None


async def capture_material(model_id: str, provider: str, context: dict, local_sha256: str | None) -> dict:
    """Write a new capture generation, leaving earlier captures usable on refresh."""
    generation = uuid.uuid4().hex
    relative_root = Path(config.METADATA_DIR_NAME) / 'supporting' / model_id / generation
    root = safe_resolve(config.LIBRARY_PATH, str(relative_root))
    root.mkdir(parents=True, exist_ok=False)
    capture = {'generation': generation, 'captured_at': to_iso(get_now()), 'provider': provider, 'files': [], 'usage': {},
               'verification': {'local_sha256': local_sha256}, 'identity': {}, 'permissions': {}}

    def save(path, data, kind, label=None):
        if isinstance(data, str):
            data = data.encode('utf-8')
        dest = safe_resolve(root, path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        record = {'kind': kind, 'label': label or path, 'status': 'captured',
                  'path': str(relative_root / path), 'size': len(data),
                  'sha256': hashlib.sha256(data).hexdigest()}
        capture['files'].append(record)
        return record

    def save_json(path, data, kind, label=None):
        return save(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n', kind, label)

    def unavailable(kind, label, reason, url=None):
        record = {'kind': kind, 'label': label, 'status': 'unavailable', 'reason': reason}
        if url:
            record['url'] = url
        capture['files'].append(record)

    semaphore = asyncio.Semaphore(4)
    async def retrieve(url, path, kind, label=None, expected=None):
        async with semaphore:
            try:
                data = await fetch_document(url, provider)
                if expected and hashlib.sha256(data).hexdigest() != expected.lower():
                    raise ValueError('Supporting file SHA-256 does not match upstream')
                if kind == 'workflow' and path.endswith('.json'):
                    if not isinstance(json.loads(data), (dict, list)):
                        raise ValueError('Linked workflow is not a JSON object or list')
                embedded = None
                if kind == 'preview' and not path.endswith('.mp4'):
                    try:
                        with Image.open(BytesIO(data)) as image:
                            embedded = image.info.get('workflow')
                            image.verify()
                    except Exception:
                        raise ValueError('Preview response is not a valid image')
                record = save(path, data, kind, label)
                record['source_url'] = url
                if embedded:
                    try:
                        workflow = json.loads(embedded)
                        if isinstance(workflow, dict):
                            save_json('workflows/' + Path(path).stem + '-embedded.json', workflow, 'workflow', 'Workflow embedded in ' + (label or path))
                    except (ValueError, TypeError):
                        pass
                if expected:
                    record['verification'] = 'matched-upstream'
            except (httpx.HTTPError, ValueError, OSError) as exc:
                reason = f'Upstream returned HTTP {exc.response.status_code}' if isinstance(exc, httpx.HTTPStatusError) else str(exc) if isinstance(exc, ValueError) else 'Source could not be downloaded'
                unavailable(kind, label or path, reason, url)

    jobs = []
    if provider == 'civitai':
        model, version, selected = (context[key] for key in ('model', 'version', 'file'))
        capture['identity'] = {'model_id': model['id'], 'version_id': version['id'], 'file_id': selected['id'],
                               'filename': selected['name'], 'published_sha256': context['sha256']}
        capture['verification'].update(status='matched-upstream' if local_sha256 == context['sha256'] else 'not-verified', published_sha256=context['sha256'])
        capture['usage'] = civitai_usage(model, version)
        capture['permissions'] = {key: value for key, value in model.items()
                                  if key.startswith('allow') or key in ('license', 'licenseUrl')}
        save_json('model.json', model, 'metadata', 'Complete model API response')
        save_json('version.json', version, 'metadata', 'Complete version API response')
        save('model-description.html', model.get('description') or '', 'description', 'Original model description')
        save('version-description.html', version.get('description') or '', 'description', 'Original version description')
        save_json('permissions.json', capture['permissions'], 'permissions', 'Publisher permissions')
        save_json('usage.json', capture['usage'], 'usage', 'Structured usage and training information')
        if not any('license' in (f.get('type', '') + f.get('name', '')).lower() for f in version.get('files', [])):
            unavailable('license', 'License text', 'No separate license text was published; publisher permission fields are preserved')
        links = _Links()
        links.feed((model.get('description') or '') + (version.get('description') or ''))
        for index, url in enumerate(dict.fromkeys(links.urls)):
            if index >= 20:
                unavailable('workflow', 'Linked workflow', 'Workflow capture limit reached', url)
                continue
            if url.startswith('https://github.com/') and '/blob/' in url:
                url = url.replace('https://github.com/', 'https://raw.githubusercontent.com/', 1).replace('/blob/', '/', 1)
            suffix = Path(urlsplit(url).path).suffix.lower()
            if suffix not in ('.json', '.png', '.webp', '.zip'):
                suffix = '.download'
            jobs.append(retrieve(url, f'workflows/linked-{index+1:02d}{suffix}', 'workflow', 'Supplied linked workflow'))
        images = version.get('images', [])
        for index, image in enumerate(images):
            label = f'Preview {index+1}'
            if index >= MAX_PREVIEWS:
                unavailable('preview', label, 'Preview capture limit reached', image.get('url'))
                continue
            save_json(f'previews/{index+1:02d}.json', image,
                      'generation-metadata' if image.get('meta') else 'preview-metadata', label + ' source metadata')
            if not image.get('meta'):
                unavailable('generation-metadata', label + ' generation settings', 'No generation metadata was published for this preview')
            url = image.get('url')
            if url:
                suffix = Path(urlsplit(url).path).suffix.lower()
                if suffix not in ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.mp4'):
                    suffix = '.mp4' if image.get('type') == 'video' else '.image'
                jobs.append(retrieve(url, f'previews/{index+1:02d}{suffix}', 'preview', label))
            meta = image.get('meta') or {}
            if isinstance(meta, dict):
                for key in ('workflow', 'comfyWorkflow'):
                    if isinstance(meta.get(key), dict):
                        save_json(f'workflows/preview-{index+1:02d}-{key}.json', meta[key], 'workflow', 'Workflow supplied with ' + label)
        if not images:
            unavailable('preview', 'Previews', 'No previews were published for this version')
        for item in version.get('files', []):
            if item['id'] == selected['id'] or item.get('type') == 'Model':
                continue
            name = sanitize_filename(item.get('name') or str(item['id']))
            kind = 'license' if 'license' in name.lower() else 'workflow' if 'workflow' in name.lower() else 'attachment'
            if item.get('sizeKB', 0) * 1024 > MAX_DOCUMENT_BYTES:
                unavailable(kind, name, 'Supporting file exceeds the 32 MiB capture limit')
            else:
                jobs.append(retrieve(f"https://civitai.com/api/download/models/{version['id']}?fileId={item['id']}",
                                     f"attachments/{item['id']}-{name}", kind, name, (item.get('hashes') or {}).get('SHA256')))
    elif provider == 'huggingface':
        info, files, parsed = (context[key] for key in ('info', 'files', 'parsed'))
        capture['identity'] = {'repo_id': parsed['repo_id'], 'commit': info['commit'], 'filename': parsed['filename']}
        expected = context.get('sha256')
        capture['verification'].update(status='matched-upstream' if expected and local_sha256 == expected else 'not-verified' if not local_sha256 else 'local-hash-only', published_sha256=expected)
        save_json('repository.json', info.get('raw', info), 'metadata', 'Complete pinned repository API response')
        save_json('files.json', files, 'metadata', 'Pinned repository file inventory')
        card_data = info.get('raw', {}).get('cardData') or {}
        capture['usage'] = {'base_family': card_data.get('base_model'),
                            'activation': {'status': 'not-published', 'trigger_words': [], 'prompt_prefixes': []},
                            'training': {'status': 'see-source-material'}}
        capture['permissions'] = {key: card_data[key] for key in ('license', 'license_name', 'license_link') if card_data.get(key)}
        training = {key: card_data[key] for key in ('datasets', 'training', 'trainingDetails', 'training_parameters') if card_data.get(key)}
        capture['usage']['training'] = {'status': 'published' if training else 'not-published', 'details': training or None}
        instance_prompt = card_data.get('instance_prompt')
        if instance_prompt:
            capture['usage']['activation'] = {'status': 'published', 'trigger_words': [],
                                               'prompt_prefixes': [instance_prompt], 'evidence': 'HF model-card instance_prompt'}
        selected_dir = Path(parsed['filename']).parent
        parents = {selected_dir, *selected_dir.parents}
        for item in files:
            name = item['filename']
            kind = _hf_kind(name)
            if not kind:
                continue
            if Path(name).parent not in parents and not any(Path(name).parent == parent / 'tokenizer' for parent in parents) and kind not in ('description', 'license'):
                continue
            if item.get('size', 0) > MAX_DOCUMENT_BYTES:
                unavailable(kind, name, 'Supporting file exceeds the 32 MiB capture limit')
                continue
            jobs.append(retrieve(item['download_url'], 'files/' + name, kind, name, item.get('sha256')))
    await asyncio.gather(*jobs)
    if provider == 'civitai' and not any(item['kind'] == 'workflow' for item in capture['files']):
        unavailable('workflow', 'Supplied workflows', 'No linked or embedded workflow was published in the source metadata')
    if provider == 'huggingface':
        for item in capture['files']:
            if item.get('status') == 'captured' and item['kind'] in ('tokenizer', 'config') and item['path'].endswith('.json'):
                try:
                    data = json.loads(safe_resolve(config.LIBRARY_PATH, item['path']).read_text())
                    if isinstance(data, dict) and data.get('chat_template'):
                        capture['files'].append({**item, 'kind': 'chat-template', 'label': 'Chat template embedded in ' + item['label']})
                        break
                except (ValueError, OSError):
                    pass
    if provider == 'huggingface':
        for kind in ('description', 'license', 'config', 'tokenizer', 'chat-template', 'shard-index', 'workflow'):
            if not any(item['kind'] == kind for item in capture['files']):
                unavailable(kind, kind.replace('-', ' ').capitalize(), 'No separate matching file was published at the selected commit')
    save_json('capture.json', {key: value for key, value in capture.items()}, 'manifest', 'Source capture inventory')
    return capture


def preservation_view(model) -> dict | None:
    """One presentation shape for new captures and existing imported archives."""
    from .descriptions import _details
    if model.preservation:
        view = dict(model.preservation)
    elif model.archive_snapshot and model.archive_manifest_path:
        manifest = model.archive_snapshot
        original_usage = manifest.get('usage') or {}
        activation = original_usage.get('activation') or {}
        words = activation.get('trigger_words') or []
        view = {'provider': model.source.provider, 'identity': manifest.get('source', {}),
                'verification': {'status': 'recorded-at-import', 'local_sha256': (model.hash or {}).get('sha256')},
                'usage': {'base_family': manifest.get('compatibility', {}).get('family'),
                          'activation': {'status': 'published' if words else 'not-published', 'trigger_words': words,
                                         'prompt_prefixes': [activation['prompt_prefix']] if activation.get('prompt_prefix') else []},
                          'recommended': original_usage.get('recommended', {}),
                          'training': {'status': 'see-source-material'},
                          'author_guidance': ''},
                'permissions': manifest.get('license', {}),
                'files': [{'kind': f.get('role'), 'label': f['path'], 'path': f['path'], 'status': 'captured',
                           'size': f.get('size'), 'sha256': f.get('sha256'), 'origin': 'archive'}
                          for f in manifest.get('files', []) if f.get('role') != 'weights']}
    else:
        return None
    usage = view.get('usage', {})
    view['settings_markdown'] = _details(usage.get('recommended') or {})
    view['training_markdown'] = _details(usage.get('training', {}).get('details') or {})
    view['permissions_markdown'] = _details(view.get('permissions') or {})
    return view


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


async def refresh_material(model_id: str):
    """Re-verify source identity and replace only the preserved-source fields."""
    from . import civitai, huggingface
    from .metadata import load_model, save_model, rebuild_index, metadata_write_lock
    model = load_model(model_id)
    if not model:
        raise ValueError('Model not found')
    payload = safe_resolve(config.LIBRARY_PATH, model.relative_path)
    original_stat = payload.stat()
    local_hash = await asyncio.to_thread(_file_hash, payload)
    provider = model.source.provider
    if provider == 'civitai':
        if model.source.version_id:
            url = f'https://civitai.com/api/download/models/{model.source.version_id}'
        else:
            original_source = (model.archive_snapshot or {}).get('source') or {}
            url = original_source.get('url') or model.source.url or ''
        context = await civitai.resolve_file(url, model.source.model_id, model.source.version_id,
                                            model.source.file_id, local_sha256=local_hash)
    elif provider == 'huggingface':
        repo_id, commit, filename = model.source.repo_id, model.source.commit, model.source.filename
        if not repo_id or not commit:
            raise ValueError('A pinned Hugging Face repository and commit are required to refresh this model')
        commit = huggingface._full_commit(commit)
        info = await huggingface.get_repo_info(repo_id, commit)
        files = await huggingface.list_repo_files(repo_id, commit)
        selected = next((f for f in files if f['filename'] == filename), None)
        if selected is None:
            matches = [f for f in files if f.get('sha256') == local_hash]
            selected = matches[0] if len(matches) == 1 else None
        if selected is None:
            raise ValueError('Cannot identify the original file at the pinned Hugging Face commit')
        if selected.get('sha256') and selected['sha256'].lower() != local_hash:
            raise ValueError('Local file does not match the published Hugging Face SHA-256')
        context = {'info': info, 'files': files, 'parsed': {'repo_id': repo_id, 'filename': selected['filename']},
                   'sha256': selected.get('sha256')}
    else:
        raise ValueError('Source refresh currently requires a Hugging Face or Civitai source')
    captured = await capture_material(model_id, provider, context, local_hash)
    saved = False
    try:
        with metadata_write_lock:
            # Reload after network I/O so concurrent personal edits are never overwritten.
            current = load_model(model_id)
            if current is None:
                raise ValueError('Model was removed during source capture')
            if current.relative_path != model.relative_path:
                raise ValueError('Model path changed during source capture; retry the refresh')
            current_stat = payload.stat()
            if (current_stat.st_size, current_stat.st_mtime_ns, current_stat.st_ino) != (original_stat.st_size, original_stat.st_mtime_ns, original_stat.st_ino):
                raise ValueError('Model bytes changed during source capture; retry the refresh')
            current.preservation = captured
            if provider == 'civitai':
                identity = captured['identity']
                for key in ('model_id', 'version_id', 'file_id', 'published_sha256'):
                    setattr(current.source, key, identity[key])
            current.hash = {'sha256': local_hash}
            save_model(current)
            saved = True
            rebuild_index()
    finally:
        if not saved:
            directory = safe_resolve(config.LIBRARY_PATH, str(Path(config.METADATA_DIR_NAME) / 'supporting' / model_id / captured['generation']))
            shutil.rmtree(directory, ignore_errors=True)
    return preservation_view(current)

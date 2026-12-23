"""Exercise report evidence/search/compare/export with real stores and isolated Documents."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import tempfile
import time
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

SEED = '''
import hashlib
import json
from alphalab import StrategyRepository
from alphalab.dataio.runtime import OperationsStore
from alphalab.validation.repository import ValidationRepository
repo = StrategyRepository()
repo.clone_project('sdk-v1-default', 'research')
package = repo.get_package('research')
repo.record_factor_evidence('research', 'momentum_20d', 'main', {
    'project_id': 'research', 'revision': package['revision'],
    'source_sha256': package['source_sha256'], 'status': 'insufficient',
    'summary': {'observations': 3, 'mean_rank_ic': 0.02}, 'rows': [],
}, {'start_date': '2024-01-01', 'end_date': '2025-01-01', 'parameters': {'window': 20}},
    {'universe': 'research_universe', 'start_date': '2024-01-01', 'end_date': '2025-01-01'},
    {'forward_return': 'next_open_to_open'}, {'scope': 'strategy_package'})
validation = ValidationRepository()
validation.get_or_create('research')
validation.close()
OperationsStore().save_recipe_draft('research', '# recipe\\n')
manifest = {'version': 1, 'datasets': ['rq.bars'], 'files': [], 'captured_at': '2026-01-01T00:00:00Z'}
manifest_id = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
provenance = json.dumps({
    'data_manifest_id': manifest_id,
    'data': {'kind': 'data_snapshot', 'manifest': {'id': manifest_id, **manifest}},
})
with repo._conn as db:
    for group, costs in [('original', (0, 10)), ('swapped', (10, 0)), ('replay', (0, 10))]:
        for revision, cost in enumerate(costs, start=1):
            db.execute(
                """INSERT INTO backtests(
                       id, config_yaml, strategy_project_id, strategy_revision, strategy_source_sha256,
                       validation_revision, validation_source_sha256, start_date, end_date,
                       settings_json, provenance_json
                   ) VALUES (?, '', 'research', ?, ?, 1, 'validation-fixture', '2024-01-01', '2025-01-01', ?, ?)""",
                (f'{group}-{revision}', revision, f'strategy-fixture-{revision}',
                 json.dumps({'commission_bps': cost}), provenance),
            )
repo.close()
print(manifest_id)
'''
HARNESS = '''
import React from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { LanguageProvider } from '/src/contexts/LanguageContext'
import { ThemeProvider } from '/src/contexts/ThemeContext'
import { WorkspaceProvider } from '/src/contexts/WorkspaceContext'
import { StrategySdkProvider } from '/src/contexts/StrategySdkContext'
import { AgentPromptProvider } from '/src/contexts/AgentPromptContext'
import { ReportWorkbenchWidget } from '/src/widgets/research/ReportWorkbench'
import '/src/index.css'
import '/src/styles.css'
createRoot(document.getElementById('root')).render(<QueryClientProvider client={new QueryClient()}>
  <LanguageProvider><ThemeProvider><WorkspaceProvider><StrategySdkProvider><AgentPromptProvider><ReportWorkbenchWidget /></AgentPromptProvider></StrategySdkProvider></WorkspaceProvider></ThemeProvider></LanguageProvider>
</QueryClientProvider>)
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def ready(url, process):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('Preview server exited')
        try:
            with urllib.request.urlopen(url, timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError('Preview did not become ready')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', required=True)
    parser.add_argument('--chromium', help='Optional installed Chromium or Edge executable')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    from playwright.sync_api import expect, sync_playwright
    root = Path(__file__).resolve().parents[1]
    desktop = root / 'apps' / 'desktop'
    name = f'report-check-{uuid4().hex}'
    html, tsx = desktop / f'{name}.html', desktop / f'{name}.tsx'
    processes = []

    def stop_servers():
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    try:
        with tempfile.TemporaryDirectory(prefix='report-ui-') as temp, ExitStack() as cleanup:
            # Windows keeps servers.log locked until both processes exit.
            cleanup.callback(stop_servers)
            state = Path(temp)
            env = {**os.environ, 'PYTHONPATH': str(root), 'ALPHALAB_RUNTIME_DIR': str(state / 'runtime'),
                   'ALPHALAB_APP_DATA_DIR': str(state / 'app'), 'ALPHALAB_CACHE_DIR': str(state / 'cache')}
            seed = subprocess.run([args.python, '-c', SEED], cwd=root, env=env, check=True, capture_output=True, text=True)
            manifest_id = seed.stdout.strip()
            api_port, web_port = free_port(), free_port()
            api_url = f'http://127.0.0.1:{api_port}'
            with (state / 'servers.log').open('w+') as log:
                code = "from fastapi import FastAPI; from apps.api.routers.conexus import router; import uvicorn; app=FastAPI(); app.include_router(router); uvicorn.run(app,host='127.0.0.1',port=" + str(api_port) + ")"
                processes.append(subprocess.Popen([args.python, '-c', code], cwd=root, env=env, stdout=log, stderr=log))
                ready(api_url + '/openapi.json', processes[-1])
                html.write_text(f'<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head><body><div id="root"></div><script type="module" src="/{name}.tsx"></script></body></html>')
                html.write_text(html.read_text().replace('<head>', '<head><script>localStorage.setItem("alphalab-language","zh");localStorage.setItem("alphalab-language-default-version","3");</script>'))
                tsx.write_text(HARNESS)
                processes.append(subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--port', str(web_port)], cwd=desktop,
                    env={**env, 'WEB_ONLY': '1', 'ALPHALAB_API_ORIGIN': api_url}, stdout=log, stderr=log))
                url = f'http://127.0.0.1:{web_port}/{name}.html'
                ready(url, processes[-1])
                references = [
                    {'kind': 'strategy_package', 'revision': 1},
                    {'kind': 'validation_package', 'revision': 1},
                    {'kind': 'recipe_revision', 'revision': 1},
                    {'kind': 'data_manifest'},
                ]
                nodes = []
                reports = [
                    ('evidence', 'Momentum review', references),
                    ('second', 'Second report', references),
                ]
                for group in ('original', 'swapped', 'replay'):
                    runs = [{'kind': 'backtest', 'id': f'{group}-{revision}'} for revision in (1, 2)]
                    if group == 'replay':
                        runs.reverse()
                    reports.append((group, group.title(), [*runs, {'kind': 'data_manifest', 'id': manifest_id}]))
                for report_id, title, report_references in reports:
                    nodes.append({
                        'id': report_id, 'type': 'document', 'description': 'AlphaLab quantitative report',
                        'label': title, 'updatedAt': '2026-01-01T00:00:00Z',
                        'values': {'content': f'# {title}\n\nFixed evidence.', 'data': {
                            'provenance': {'projectId': 'research', 'references': report_references},
                        }},
                    })
                with sync_playwright() as browser_api:
                    browser = browser_api.chromium.launch(headless=True, executable_path=args.chromium)
                    page = browser.new_page(viewport={'width': 1280, 'height': 900})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.route('**/api/conexus/workspace', lambda route: route.fulfill(
                        status=200, content_type='application/json', body=json.dumps({'workspace': {'nodes': nodes}}),
                    ))
                    page.goto(url)
                    page.get_by_role('button', name='证据', exact=True).click()
                    evidence = page.get_by_role('region', name='报告证据')
                    expect(evidence).to_have_attribute('aria-busy', 'false')
                    for kind in ('strategy_package', 'validation_package'):
                        expect(evidence.locator('article').filter(has_text=kind)).to_contain_text('已验证')
                    expect(page.get_by_text('Data manifest unavailable', exact=False).first).to_be_visible()
                    if args.output:
                        args.output.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(args.output / 'report-evidence.png'))
                    page.get_by_role('button', name='比较', exact=True).click()
                    compare = page.locator('.report-compare-panel')
                    expect(compare.get_by_text('Fixed evidence.', exact=False)).to_have_count(2)
                    compare.get_by_label('原报告').select_option('original')
                    target = compare.get_by_label('目标报告')
                    target.select_option('swapped')
                    difference = '各次回测的代码版本、日期、执行设置或快照组合不同。'
                    expect(compare.get_by_text(difference, exact=True)).to_be_visible()
                    with page.expect_download() as exported:
                        compare.get_by_role('button', name='导出比较').click()
                    result = json.loads(exported.value.path().read_text())
                    assert result['validation_state'] == 'ready' and result['comparability'] == difference
                    assert result['left']['report']['id'] == 'original'
                    assert result['right']['report']['id'] == 'swapped'
                    if args.output:
                        page.screenshot(path=str(args.output / 'report-comparison-swapped.png'))
                    target.select_option('replay')
                    expect(compare.get_by_text('已核对双方的代码版本、样本、设置和数据快照。')).to_be_visible()
                    page.get_by_label('搜索报告正文或 ID…').fill('Second')
                    expect(page.get_by_text('Second report', exact=True).first).to_be_visible()
                    expect(page.get_by_text('Momentum review', exact=True)).to_have_count(0)
                    page.get_by_role('button', name='导出证据', exact=True).click()
                    page.set_viewport_size({'width': 390, 'height': 800})
                    page.get_by_role('button', name='证据', exact=True).click()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    if args.output:
                        page.screenshot(path=str(args.output / 'report-evidence-narrow.png'))
                    assert not errors, errors
                    browser.close()
                print('PASS: evidence, search, swapped costs, matching replay, JSON export and narrow layout')
    finally:
        html.unlink(missing_ok=True)
        tsx.unlink(missing_ok=True)


if __name__ == '__main__':
    main()

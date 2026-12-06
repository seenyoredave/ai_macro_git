"""One offline acceptance command for the data acquisition upgrade.

Run from the application directory: python helpers/data_pipeline_acceptance_test.py
Optional --captures-dir replays the previously saved provider responses.
Every suite runs in a temporary copy; the owner's working tree is untouched.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    'api_access_smoke_test', 'alpha_acquisition_smoke_test',
    'acquisition_integrity_smoke_test', 'pipeline_acquisition_smoke_test',
    'pipeline_contract_diagnostic_smoke_test', 'pipeline_contract_replay_test',
    'integrated_refresh_reliability_smoke_test', 'incremental_pipeline_smoke_test',
    'source_integrity_smoke_test', 'provider_completeness_smoke_test',
    'final_pipeline_integrity_smoke_test', 'market_observation_integrity_smoke_test',
    'yfinance_resilience_smoke_test', 'financial_conditions_integrity_smoke_test',
    'release_3097_smoke_test',
    'snapshot_writer_smoke_test', 'refresh_graph_smoke_test',
    'bdc_acquisition_smoke_test', 'issuer_debt_acquisition_smoke_test',
    'borrower_finance_refresh_smoke_test', 'borrower_balance_integrity_smoke_test', 'commercialization_acquisition_smoke_test',
    'census_acquisition_smoke_test', 'btos_acquisition_smoke_test',
    'adoption_depth_smoke_test', 'data_center_metric_rollup_test',
    'eia_generation_smoke_test', 'energy_inventory_integrity_smoke_test',
    'private_capital_refresh_smoke_test', 'pe_industry_pipeline_smoke_test',
    'pe_institutional_capacity_smoke_test', 'pe_source_probe_smoke_test',
    'pe_us_conditions_smoke_test', 'pe_us_liquidity_smoke_test',
    'pe_us_returns_smoke_test', 'pe_lp_liquidity_smoke_test',
    'structured_source_smoke_test', 'market_ercot_alfred_smoke_test', 'finance_manual_refresh_smoke_test',
    'current_context_deterministic_nlg_smoke_test', 'comparison_change_smoke_test',
    'editorial_budget_smoke_test', 'editorial_pipeline_smoke_test',
    'editorial_regression_smoke_test', 'editorial_service_smoke_test', 'editorial_prompt_quality_smoke_test',
    'connectivity_finance_performance_smoke_test',
    'startup_loader_contract_test',
)


def retained_hashes(root):
    return {p.relative_to(root).as_posix():sha256(p.read_bytes()).hexdigest()
            for name in ('archive','data') for p in (root/name).rglob('*')
            if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'}


def child(path, args):
    """Headless, blocked transport for regression fixtures, not application policy."""
    sys.path[:0] = [str(path.parent), str(path.parent.parent)]
    from helpers.streamlit_runtime_stub import install_streamlit_stub
    install_streamlit_stub()
    import requests
    import bs4  # ensure the retained loader test uses the real parser
    import urllib.request
    attempts = []
    def blocked(*_args, **_kwargs):
        attempts.append('unmocked provider operation')
        raise AssertionError('Live provider access is disabled in this acceptance test')
    requests.sessions.Session.send = blocked
    original_urlopen = urllib.request.urlopen
    def urlopen(url, *a, **kw):
        value = getattr(url, 'full_url', url)
        if str(value).lower().startswith(('http:', 'https:')):
            return blocked()
        return original_urlopen(url, *a, **kw)
    urllib.request.urlopen = urlopen
    for method in ('connect','connect_ex'):
        original = getattr(socket.socket,method)
        def guarded(self, address, _original=original):
            if self.family in (socket.AF_INET, socket.AF_INET6):
                return blocked()
            return _original(self,address)
        setattr(socket.socket,method,guarded)
    for name, attribute in (('yfinance','Ticker'), ('fredapi','Fred')):
        module=types.ModuleType(name)
        setattr(module,attribute,blocked)
        sys.modules[name]=module
    # When the production Yahoo dependency is installed, metrics imports its
    # curl transport too; guard that direct transport independently.
    try:
        import curl_cffi.requests as curl
        curl.Session.request=blocked
        curl.AsyncSession.request=blocked
    except ImportError:
        pass
    sys.argv=[str(path),*args]
    status=0
    try:
        runpy.run_path(str(path),run_name='__main__')
    except SystemExit as exc:
        status=exc.code or 0
    if attempts:
        print(f'FAIL: {len(attempts)} unmocked network operations were blocked',file=sys.stderr)
        return 1
    return status


def capture_args(directory):
    if directory is None:
        return {}
    root=Path(directory).expanduser().resolve()
    files={name:root/name for name in ('eia-supply-contract-captures.zip','pipeline-contract-captures-v3.0.8.18.zip',
                                      'pipeline-contract-captures(1).zip','pipeline-contract-captures.zip')}
    absent=[name for name,p in files.items() if not p.is_file()]
    if absent:
        raise ValueError('Missing requested capture files: '+', '.join(absent))
    return {'eia_generation_smoke_test':[str(files['eia-supply-contract-captures.zip'])],
            'incremental_pipeline_smoke_test':[str(files['pipeline-contract-captures-v3.0.8.18.zip'])],
            'pipeline_contract_replay_test':['--eia-capture',str(files['pipeline-contract-captures(1).zip']),
                                             '--census-capture',str(files['pipeline-contract-captures.zip'])]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--captures-dir',type=Path)
    parser.add_argument('--suite',action='append',choices=SUITES,help='Optional targeted regression selection')
    args=parser.parse_args()
    captures=capture_args(args.captures_dir)
    suites=tuple(args.suite or SUITES)
    env=os.environ.copy()
    # Test fixtures supply their own synthetic credentials and modes. Never
    # inherit a real credential into an isolated child.
    for key in list(env):
        if key.endswith(('_API_KEY','_API_TOKEN')) or key in {'PULSE_API_TOKEN','SEC_USER_AGENT','AI_MACRO_FORCE_FULL_REFRESH'}:
            env.pop(key,None)
    env.update(AI_MACRO_MODE='public',PYTHONDONTWRITEBYTECODE='1',OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1')
    original=retained_hashes(ROOT)
    failures=[]; unit_total=0; skipped=0
    with tempfile.TemporaryDirectory(prefix='ai-macro-acceptance-') as tmp:
        isolated=Path(tmp)/'application'
        shutil.copytree(ROOT,isolated,ignore=shutil.ignore_patterns('.git','.venv','venv','.streamlit','.env*','__pycache__','*.pyc','.DS_Store','.pytest_cache','.cache','node_modules'))
        baseline=retained_hashes(isolated)
        for name in suites:
            command=[sys.executable,str(isolated/'helpers/data_pipeline_acceptance_test.py'),'--child',str(isolated/'helpers'/f'{name}.py'),*captures.get(name,[])]
            try:
                result=subprocess.run(command,cwd=isolated,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=120)
                output=result.stdout
                count=re.search(r'Ran (\d+) tests?',output)
                skip=re.search(r'OK \(skipped=(\d+)\)',output)
                if count:unit_total+=int(count.group(1))
                if skip:skipped+=int(skip.group(1))
                if result.returncode:
                    failures.append(name)
                    print(f'FAIL {name}\n{output}',flush=True)
                else:
                    detail=f' ({count.group(1)} tests'+(f', {skip.group(1)} skipped' if skip else '')+')' if count else ''
                    print(f'PASS {name}{detail}',flush=True)
                    if name=='startup_loader_contract_test':
                        for line in output.splitlines():
                            if line.startswith('PASS '):print('  '+line,flush=True)
            except subprocess.TimeoutExpired:
                failures.append(name);print(f'FAIL {name}: exceeded test timeout',flush=True)
        after=retained_hashes(isolated)
        modified=sorted(k for k in baseline.keys()|after.keys() if baseline.get(k)!=after.get(k))
        if modified:
            failures.append('retained file integrity');print('FAIL retained files changed in isolated tests: '+', '.join(modified))
        if original!=retained_hashes(ROOT):
            failures.append('original tree integrity');print('FAIL original retained files changed during test')
    print(f'\n{len(suites)-sum(name in failures for name in suites)}/{len(suites)} suites passed; {unit_total-skipped} unittest cases executed, {skipped} skipped.',flush=True)
    print('Provider captures: '+('replayed' if captures else 'optional captures not supplied; capture-only cases skipped'))
    print('Acceptance: '+('FAIL — '+', '.join(failures) if failures else 'PASS — isolated offline tests; original retained files unchanged'))
    return int(bool(failures))


if __name__=='__main__':
    if len(sys.argv)>2 and sys.argv[1]=='--child':
        raise SystemExit(child(Path(sys.argv[2]),sys.argv[3:]))
    raise SystemExit(main())

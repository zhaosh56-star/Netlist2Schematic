"""Serial, resumable GT / frozen-baseline / current-flow placement comparison.

The baseline is evidence for comparison only. Every new drawing starts from
its original netlist, with the same seed, iteration and time limits.
"""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from html import escape
import argparse
import json
from pathlib import Path
import sys
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from tools.run_dataset import run_attempt, write_json, digest
from tools.compare_power_rails import _image_uri, _image_viewer
from tools.evaluate_passive_robustness import engine_source_files

METRICS=('wirelength','crossings','bends')


def signature():
    files=list(engine_source_files(ROOT))+[ROOT/'symbol-geometry.json']
    files+=sorted((ROOT/'analog-canvas-main/packages/components/definitions').glob('*.json'))
    return {str(p.relative_to(ROOT)):digest(p) for p in files}


def summarize(record):
    rows=record['cases'];valid=[r for r in rows if r['status']=='valid']
    old={key:sum(r['baseline']['metrics'][key] for r in valid) for key in METRICS}
    new={key:sum(r['metrics'][key] for r in valid) for key in METRICS}
    for row in valid:
        delta=[row['metrics'][k]-row['baseline']['metrics'][k] for k in METRICS]
        row['metric_change']=('same' if all(d==0 for d in delta) else
            'improved' if all(d<=0 for d in delta) else 'regressed' if all(d>=0 for d in delta) else 'mixed')
    return dict(total=len(rows),valid=len(valid),failed=[r['tag'] for r in rows if r['status']=='failed'],
        pending=[r['tag'] for r in rows if r['status'] in ('pending','running')],
        stages=dict(Counter(r['routing_stage'] for r in valid)),
        candidates=dict(Counter(r['selected_candidate'] for r in valid)),
        metric_changes=dict(Counter(r['metric_change'] for r in valid)),
        totals=dict(baseline=old,current=new),
        applied=[r['tag'] for r in valid if (r.get('module_choice') or {}).get('applied')],
        elapsed_seconds=round(sum(a['elapsed_seconds'] for r in rows for a in r['attempts']),3))


def publish(record,destination):
    record['summary']=summarize(record)
    write_json(destination/'comparison.json',record)
    def picture(path):
        return ('<a href="#embedded-image-viewer" data-svg-preview><img loading="lazy" src="'+
            _image_uri(Path(path))+'"></a>') if path else '<p>无成功图</p>'
    def numbers(metrics):
        return ' / '.join(f'{metrics[k]:g}' for k in METRICS) if metrics else '—'
    body=['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>无源与源器件布局对照</title>',
        '<style>body{font:16px/1.6 system-ui;margin:26px;color:#172536}table{border-collapse:collapse;width:100%}'
        'th,td{border:1px solid #ccc;padding:7px}section{border:1px solid #ccc;padding:18px;margin:28px 0}'
        '.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}img{width:100%;height:550px;object-fit:contain}'
        'pre{white-space:pre-wrap;overflow-wrap:anywhere}.mixed,.regressed{background:#fff3da}</style>',
        '<h1>无源与源器件布局：GT / 冻结基线 / 新版</h1>',
        '<p>新图全部从原网表重新布局、SA、布线和验收，不复用旧线路。数值顺序为线长 / 交叉 / 折角。'
        'GT仅作视觉参考。基线和新版均采用同一随机种子、迭代数和各阶段预算。总线结果单独标记为降级，不计完整成功。</p>',
        '<p>有源框架在附件收尾中保持不动；若最终选择了不同候选，整图框架也可能变化，表中单独注明。</p>',
        ''.join('<p>'+escape(note)+'</p>' for note in record.get('review_notes',[])),
        '<pre>'+escape(json.dumps(record['summary'],ensure_ascii=False,indent=2))+'</pre>',
        '<table><tr><th>样例</th><th>基线</th><th>新版</th><th>候选／阶段</th><th>耗时</th><th>变化</th></tr>']
    for r in record['cases']:
        seconds=sum(a['elapsed_seconds'] for a in r['attempts'])
        body.append('<tr class="'+r.get('metric_change','')+'"><td><a href="#'+r['tag']+'">'+r['tag']+'</a></td><td>'+
            numbers(r['baseline']['metrics'])+'</td><td>'+numbers(r.get('metrics'))+'</td><td>'+
            escape(str(r.get('selected_candidate','—'))+' / '+r.get('routing_stage',r['status']))+'</td><td>'+f'{seconds:.1f}s'+
            '</td><td>'+r.get('metric_change','—')+'</td></tr>')
    body.append('</table>')
    for r in record['cases']:
        if r['status'] in ('pending','running'):continue
        old=r['baseline'];current=Path(r['placement']) if r.get('placement') else None
        body.append('<section id="'+r['tag']+'"><h2>'+escape(r['tag']+' '+Path(r['source']).stem)+'</h2><div class="grid">'+
            '<div><b>GT</b>'+picture(r.get('ground_truth'))+'</div><div><b>冻结基线 '+numbers(old['metrics'])+'</b>'+picture(old.get('formal_svg') or old['clean_svg'])+
            '</div><div><b>新版 '+numbers(r.get('metrics'))+'</b>'+picture(r.get('formal_svg') or r.get('clean_svg'))+'</div></div>')
        body.append('<p>候选：'+str(old.get('selected_candidate'))+' → '+str(r.get('selected_candidate'))+
            '；有源位置及朝向与基线相同：'+str(r.get('active_geometry_unchanged'))+'</p>')
        if r.get('review_note'):
            body.append('<p><strong>复核说明：</strong>'+escape(r['review_note'])+'</p>')
        body.append('<details><summary>动作、候选与恢复诊断</summary><pre>'+escape(json.dumps(dict(
            status=r['status'],attempts=r['attempts'],module_choice=r.get('module_choice'),
            candidate_pipeline=r.get('candidate_pipeline'),severe_detours=r.get('detours')),
            ensure_ascii=False,indent=2))+'</pre></details></section>')
    body.append('</html>')
    path=destination/'index.html.tmp';path.write_text(_image_viewer(''.join(body)),encoding='utf8');path.replace(destination/'index.html')


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--baseline',type=Path,required=True)
    p.add_argument('--out-dir',type=Path,required=True)
    p.add_argument('--cases',nargs='*')
    args=p.parse_args(argv);destination=args.out_dir.resolve();destination.mkdir(parents=True,exist_ok=True)
    frozen=json.loads(args.baseline.read_text(encoding='utf8'));hashes=signature()
    manifest=destination/'comparison.json'
    if manifest.is_file():
        record=json.loads(manifest.read_text(encoding='utf8'))
        if record['engine_hashes']!=hashes:raise ValueError('Engine changed; use a new output directory')
        if record['baseline_sha256']!=digest(args.baseline):raise ValueError('Baseline changed')
    else:
        rows=[]
        for original in frozen['cases']:
            row={k:deepcopy(original[k]) for k in ('tag','source','dataset','cell','device_count','ground_truth','source_sha256','gt_sha256')}
            row.update(status='pending',attempts=[],baseline={k:deepcopy(original.get(k)) for k in
                ('placement','clean_svg','formal_svg','metrics','routing_stage','selected_candidate','attempts')})
            row['baseline']['placement_sha256']=digest(row['baseline']['placement']);rows.append(row)
        record=dict(format='passive-goal-comparison-v1',status='running',baseline=str(args.baseline.resolve()),
            baseline_sha256=digest(args.baseline),engine_hashes=hashes,cases=rows,
            seed=frozen['seed'],iterations=frozen['iterations'],time_seconds=frozen['time_seconds'])
    options=SimpleNamespace(seed=record['seed'],iterations=record['iterations'],time_seconds=record['time_seconds'])
    publish(record,destination)
    for row in record['cases']:
        if args.cases and row['tag'] not in args.cases:continue
        if row['status'] in ('valid','failed','degraded'):continue
        if row['status']=='running':raise ValueError('Inspect previous running process before resuming: '+row['tag'])
        for path,expected in ((row['source'],row['source_sha256']),
                              (row['ground_truth'],row['gt_sha256']),
                              (row['baseline']['placement'],row['baseline']['placement_sha256'])):
            if path and digest(path)!=expected:raise ValueError('Frozen input/result changed: '+str(path))
        if signature()!=hashes:raise ValueError('Engine changed during evaluation')
        row['status']='running';publish(record,destination)
        print('START',row['tag'],Path(row['source']).name,flush=True)
        result=run_attempt(row,None,1,destination,options)
        row['status']='failed'
        if result:
            row.update(result,status='degraded' if result['routing_stage']=='bus_fallback' else 'valid')
            data=json.loads(Path(result['placement']).read_text(encoding='utf8'))
            old=json.loads(Path(row['baseline']['placement']).read_text(encoding='utf8'))
            row['module_choice']=data.get('passive_skeleton',{}).get('normal_choice')
            row['candidate_pipeline']=data.get('candidate_pipeline')
            row['detours']=data.get('quality',{}).get('details',{}).get('per_net')
            from netlist2schematic.common.sa_saved import load_placement
            from netlist2schematic.plugins.passive_skeleton.plan import ACTIVE
            _,_,_,before,oldcomps,_,oldindex=load_placement(row['baseline']['placement'])
            _,_,_,after,comps,_,index=load_placement(result['placement'])
            row['active_geometry_unchanged']=all(before.pos_of(oldindex[c['id']])==after.pos_of(i)
                and before.orient[oldindex[c['id']]]==after.orient[i] for i,c in enumerate(comps) if c['symbol'] in ACTIVE)
            row['before_active_rows']={c['id']:before.cell_of[oldindex[c['id']]][0] for c in comps if c['symbol'] in ACTIVE}
            row['after_active_rows']={c['id']:after.cell_of[index[c['id']]][0] for c in comps if c['symbol'] in ACTIVE}
        if signature()!=hashes:raise ValueError('Engine changed during evaluation')
        row['inputs_unchanged']=digest(row['source'])==row['source_sha256']
        # Preserve the completed run even if optional HTML publication fails.
        write_json(destination/'latest-attempt.json',row)
        publish(record,destination)
        print('DONE',row['tag'],row['status'],row.get('metrics'),row['attempts'][-1]['elapsed_seconds'],flush=True)
    record['status']='complete' if all(r['status'] in ('valid','failed','degraded') for r in record['cases']) else 'partial'
    publish(record,destination)


if __name__=='__main__':main()

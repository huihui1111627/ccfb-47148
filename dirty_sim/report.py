"""生成自包含 HTML 报告：脏数据/阈值曲线、每进程卡顿时间段、参数前后对比。"""

PALETTE = ["#4fc3f7", "#aed581", "#ce93d8", "#fff176", "#ff8a65", "#80cbc4", "#f48fb1"]


def _fmt_ms(ms):
    if ms >= 1000:
        return f"{ms/1000:.2f}s"
    return f"{ms:.0f}ms"


def render(data, path):
    import json
    js_data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    html = _HEAD + _body_py(data) + "<script>const DATA=" + js_data + ";</script>" + _JS + "</body></html>"
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


_HEAD = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>脏数据写回 / 写入节流仿真报告</title>
<style>
body{background:#14171c;color:#dde3ea;font:14px/1.6 -apple-system,"PingFang SC",sans-serif;margin:0;padding:24px;max-width:1180px;margin:auto}
h1{font-size:22px}h2{font-size:18px;margin-top:8px}h3{font-size:15px;color:#9fb0c3}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:16px 0}
.tab{padding:6px 14px;background:#1e242d;border:1px solid #2c3540;border-radius:6px;cursor:pointer}
.tab.on{background:#2f3a48;color:#fff}
.panel{display:none}.panel.on{display:block}
canvas{background:#191e26;border:1px solid #2c3540;border-radius:6px;margin:6px 0;display:block}
table{border-collapse:collapse;margin:8px 0;font-size:13px}
td,th{border:1px solid #2c3540;padding:4px 10px;text-align:right}th{background:#1e242d;text-align:center}
td.l,th.l{text-align:left}
.box{background:#1e242d;border:1px solid #2c3540;border-radius:6px;padding:10px 14px;margin:8px 0}
.warn{color:#ffb74d}.bad{color:#ef5350}.good{color:#aed581}
code,pre{font-family:Menlo,monospace;font-size:12.5px;color:#9fd3ff}
pre{background:#10141a;padding:10px;border-radius:6px;overflow:auto}
.legend span{display:inline-block;margin-right:14px;font-size:12px}
.dot{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
</style></head><body>
"""


def _summary_table(rows, headers):
    out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"]
    for r in rows:
        out.append("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>")
    out.append("</table>")
    return "".join(out)


def _run_summary_row(label, s):
    return [label, s["n_episodes"], _fmt_ms(s["pause_max_ms"]), _fmt_ms(s["max_stall_ms"]),
            _fmt_ms(s["total_stall_ms"]),
            f'{s["max_dirty_mb"]:.0f}MB', f'{s["max_loss_s"]:.2f}s',
            (f'{s["period_ms"]/1000:.1f}s' if s["period_ms"] else "—"),
            ", ".join(f"{k}×{v}" for k, v in s["reasons"].items()) or "—"]


_SUM_HEADERS = ["配置", "卡顿事件数", "单次暂停max", "节流期最长", "累计节流",
                "峰值脏数据", "断电最多丢", "卡顿周期", "触发原因(次数)"]
_PROC_HEADERS = ["进程", "卡顿事件数", "暂停次数", "单次暂停max", "节流期最长", "累计节流", "触发原因"]


def _proc_table(summary):
    rows = []
    for name, p in summary["per_proc"].items():
        rows.append([name, p["count"], p["pause_count"], _fmt_ms(p["pause_max_ms"]),
                     _fmt_ms(p["max_ms"]), _fmt_ms(p["total_ms"]),
                     ", ".join(f"{k}×{v}" for k, v in p["reasons"].items()) or "—"])
    return _summary_table(rows, _PROC_HEADERS)


def _body_py(data):
    h = ["<h1>内核页缓存脏数据写回 / 写入节流仿真报告</h1>",
         f'<div class="box">目标约束：单次卡顿 ≤ <b>{data["targets"]["max_stall_ms"]}ms</b>，'
         f'断电丢失 ≤ <b>{data["targets"]["max_loss_s"]}s</b> 数据。'
         "仿真步长 1ms（另用 10/100ms 步长做收敛核对）。模型：dirty_background_* 触发 flusher 后台写回；"
         "dirty_* 阈值触发 balance_dirty_pages 睡眠节流；per-bdi 按盘带宽份额分摊限额；"
         "memcg 容器按自身内存上限单独计阈值。</div>"]
    # tabs
    h.append('<div class="tabs" id="tabs"></div>')
    # scenario panels
    for i, sc in enumerate(data["scenarios"]):
        h.append(f'<div class="panel" id="panel-{i}">')
        h.append(f'<h2>{sc["meta"]["name"]} — {sc["meta"]["desc"]}</h2>')
        m = sc["meta"]
        facts = (f'内存 {m["mem_gb"]:.0f}GB｜磁盘 '
                 + "，".join(f'{k} {v:.0f}MB/s' for k, v in m["disks"].items())
                 + f'｜平均入口 {m["avg_ingress_mbps"]:.0f}MB/s｜峰值入口 {m["peak_ingress_mbps"]:.0f}MB/s')
        h.append(f'<div class="box">{facts}</div>')
        nv = sc["naive"]
        cls = "good" if nv["ok"] else "warn"
        h.append(f'<div class="box"><b>朴素估计（只看平均速度）：</b><span class="{cls}">{nv["verdict"]}</span><br>'
                 f'<b>仿真结论：</b><span class="bad">{sc["verdict"]}</span></div>')
        # charts
        h.append(f'<h3>脏数据量 vs 阈值（调参前）</h3><canvas id="c{i}-dirty" width="1140" height="300"></canvas>')
        h.append(f'<div class="legend" id="c{i}-dirty-leg"></div>')
        h.append(f'<h3>各进程被卡住的时间段（调参前）</h3><canvas id="c{i}-stall" width="1140"></canvas>')
        h.append(f'<h3>断电丢失秒数（调参前，红线=目标 {data["targets"]["max_loss_s"]}s）</h3>'
                 f'<canvas id="c{i}-loss" width="1140" height="200"></canvas>')
        # before/after table
        rows = [_run_summary_row(r["label"], r["summary"]) for r in sc["runs"]]
        h.append("<h3>参数前后对比</h3>" + _summary_table(rows, _SUM_HEADERS))
        h.append("<h3>调参前各进程明细</h3>" + _proc_table(sc["runs"][0]["summary"]))
        h.append(f'<h3>脏数据曲线：调参前后叠加</h3><canvas id="c{i}-cmp" width="1140" height="280"></canvas>')
        h.append(f'<div class="legend" id="c{i}-cmp-leg"></div>')
        h.append(f'<h3>卡顿触发原因分析</h3><div class="box">{sc["analysis_text"]}</div>')
        h.append(f'<h3>推荐参数（sysctl）</h3><pre>{sc["sysctl"]}</pre>')
        h.append('</div>')
    # validation panel
    vi = len(data["scenarios"])
    h.append(f'<div class="panel" id="panel-{vi}"><h2>验收核对</h2>')
    h.append("<h3>1. 字节守恒（产生量 = 已写回 + 残留脏数据 + 应用侧积压）</h3>" + data["validation"]["conservation_html"])
    h.append("<h3>2. 与逐毫秒参考结果核对（粗步长 vs 1ms 参考）</h3>" + data["validation"]["convergence_html"])
    h.append("<h3>3. 朴素估计 vs 仿真</h3>" + data["validation"]["naive_html"])
    h.append('</div>')
    # params panel
    h.append(f'<div class="panel" id="panel-{vi+1}"><h2>全机器参数建议汇总</h2>{data["params_html"]}</div>')
    return "".join(h)


_JS = """<script>
const TABS=[...document.querySelectorAll('.panel')].map((p,i)=>i);
const tabNames=DATA.scenarios.map(s=>s.meta.name).concat(['验收核对','参数建议']);
const tabsEl=document.getElementById('tabs');
tabNames.forEach((n,i)=>{const d=document.createElement('div');d.className='tab';d.textContent=n;
 d.onclick=()=>{document.querySelectorAll('.tab').forEach(t=>t.classList.remove('on'));
 document.querySelectorAll('.panel').forEach(p=>p.classList.remove('on'));
 d.classList.add('on');document.getElementById('panel-'+i).classList.add('on');window.scrollTo(0,0);};
 tabsEl.appendChild(d);});
tabsEl.children[0].classList.add('on');
document.getElementById('panel-0').classList.add('on');

const PAL=["#4fc3f7","#aed581","#ce93d8","#fff176","#ff8a65","#80cbc4","#f48fb1"];
function axes(ctx,W,H,pad,xmax,ymax,xunit,yunit){
 ctx.strokeStyle='#3a4452';ctx.fillStyle='#8b98a8';ctx.font='11px Menlo';ctx.lineWidth=1;
 ctx.beginPath();ctx.moveTo(pad,8);ctx.lineTo(pad,H-pad);ctx.lineTo(W-8,H-pad);ctx.stroke();
 for(let i=0;i<=5;i++){const y=8+(H-pad-8)*i/5,v=ymax*(5-i)/5;
  ctx.fillText(fmt(v,yunit),4,y+3);
  ctx.strokeStyle='#232a34';ctx.beginPath();ctx.moveTo(pad,y);ctx.lineTo(W-8,y);ctx.stroke();}
 for(let i=0;i<=6;i++){const x=pad+(W-pad-8)*i/6,v=xmax*i/6;
  ctx.fillText(fmt(v,xunit),x-12,H-pad+14);}
}
function fmt(v,u){if(u==='s')return v>=1000?(v/1000).toFixed(0)+'ks':v.toFixed(0)+'s';
 if(u==='MB')return v>=1000?(v/1000).toFixed(1)+'G':v.toFixed(0)+'M';
 if(u==='ms')return v>=1000?(v/1000).toFixed(1)+'s':v.toFixed(0)+'ms';return v.toFixed(1);}
function lineChart(id,xs,series,hlines,yunit){
 const c=document.getElementById(id);if(!c)return;const ctx=c.getContext('2d');
 const W=c.width,H=c.height,pad=44;ctx.clearRect(0,0,W,H);
 let ymax=0;series.forEach(s=>s.ys.forEach(v=>{if(v>ymax)ymax=v;}));
 (hlines||[]).forEach(l=>{if(l.y>ymax)ymax=l.y;});ymax*=1.08;
 const xmax=xs[xs.length-1];
 axes(ctx,W,H,pad,xmax,ymax,'s',yunit);
 (hlines||[]).forEach(l=>{const y=8+(H-pad-8)*(1-l.y/ymax);
  ctx.strokeStyle=l.color;ctx.setLineDash([6,4]);ctx.beginPath();ctx.moveTo(pad,y);ctx.lineTo(W-8,y);ctx.stroke();
  ctx.setLineDash([]);ctx.fillStyle=l.color;ctx.fillText(l.label,W-8-ctx.measureText(l.label).width,y-4);});
 series.forEach(s=>{ctx.strokeStyle=s.color;ctx.lineWidth=1.4;ctx.beginPath();
  s.ys.forEach((v,i)=>{const x=pad+(W-pad-8)*xs[i]/xmax,y=8+(H-pad-8)*(1-v/ymax);
   i?ctx.lineTo(x,y):ctx.moveTo(x,y);});ctx.stroke();});
 return ymax;
}
function legend(id,items){const el=document.getElementById(id);if(!el)return;
 el.innerHTML=items.map(s=>`<span><span class="dot" style="background:${s.color}"></span>${s.name}</span>`).join('');}
function stallChart(id,procs,tmax){
 const c=document.getElementById(id);const rowH=26,pad=140,top=8;
 c.height=top*2+rowH*procs.length+16;const ctx=c.getContext('2d');const W=c.width,H=c.height;
 ctx.clearRect(0,0,W,H);ctx.fillStyle='#8b98a8';ctx.font='12px Menlo';
 procs.forEach((p,i)=>{const y=top+rowH*i+4;
  ctx.fillStyle='#9fb0c3';ctx.fillText(p.name,8,y+13);
  ctx.strokeStyle='#2c3540';ctx.strokeRect(pad,y,W-pad-8,rowH-8);
  ctx.fillStyle='#ef5350';
  p.episodes.forEach(e=>{const x=pad+(W-pad-8)*e[0]/tmax,w=Math.max(1.5,(W-pad-8)*(e[1]-e[0])/tmax);
   ctx.fillRect(x,y+1,w,rowH-10);});});
 for(let i=0;i<=6;i++){const x=pad+(W-pad-8)*i/6;ctx.fillStyle='#8b98a8';
  ctx.fillText((tmax*i/6/1000).toFixed(0)+'s',x-8,H-4);}
}
DATA.scenarios.forEach((sc,i)=>{
 const before=sc.runs[0],after=sc.runs[sc.runs.length-1];
 const xs=before.series.t.map(v=>v/1000);
 const bg=before.series.bg_mb[0],lim=before.series.lim_mb[0];
 const hl=[{y:bg,color:'#ffb74d',label:'background '+fmt(bg,'MB')},
           {y:lim,color:'#ef5350',label:'limit '+fmt(lim,'MB')}];
 const ds=[{name:'总脏数据',color:PAL[0],ys:before.series.dirty_mb}];
 Object.keys(before.series.disks).forEach((k,j)=>ds.push({name:'盘:'+k,color:PAL[j+1],ys:before.series.disks[k]}));
 lineChart('c'+i+'-dirty',xs,ds,hl,'MB');legend('c'+i+'-dirty-leg',
  ds.concat([{name:'background 阈值',color:'#ffb74d'},{name:'节流阈值 limit',color:'#ef5350'}]));
 const procs=Object.keys(before.stallEpisodes).map(n=>({name:n,episodes:before.stallEpisodes[n]}));
 stallChart('c'+i+'-stall',procs,before.series.t[before.series.t.length-1]);
 lineChart('c'+i+'-loss',xs,[{name:'断电丢失秒数',color:PAL[2],ys:before.series.loss_s}],
  [{y:DATA.targets.max_loss_s,color:'#ef5350',label:'目标 '+DATA.targets.max_loss_s+'s'}],'s');
 const cmp=[{name:'调参前',color:PAL[0],ys:before.series.dirty_mb},
            {name:'调参后',color:PAL[1],ys:after.series.dirty_mb}];
 const hl2=[{y:after.series.lim_mb[0],color:'#ef5350',label:'新 limit '+fmt(after.series.lim_mb[0],'MB')}];
 lineChart('c'+i+'-cmp',xs,cmp,hl2,'MB');legend('c'+i+'-cmp-leg',cmp);
});
</script>"""

# -*- coding: utf-8 -*-
PAGE = r"""<!doctype html>
<html lang="zh-CN" data-theme="light"><head>
<meta charset="utf-8">
<title>识海 · 记忆星图</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
/* ================= §134 Unified Glacier Light & Deep-Space Dark Tokens ================= */
:root, [data-theme="light"]{
  --bg:#f4f8fd; --panel:#ffffff; --surface:#f5f8fc; --surface2:#eaf0f8; --surface3:#dce6f4;
  --line:rgba(15,35,75,.07); --line2:rgba(15,35,75,.12);
  --txt:#121b2b; --muted:#52627a; --dim:#64748b;
  --accent:#3b6cf6; --accent-hover:#2958e6; --accent-bg:rgba(59,108,246,.10);
  --cyan:#0284c7; --violet:#6d5efc;
  --ok:#10b981; --ok-txt:#047857; --warn:#d97706; --danger:#ef4444; --danger-txt:#b91c1c;
  --accent-ink:#1e46c7; --cyan-ink:#0369a1; --violet-ink:#4c35de; --temp-ink:#0f766e;
  --warn-ink:#9a3412; --warn-bg:rgba(217,119,6,.12);
  --ok-bg:rgba(16,185,129,.12); --danger-bg:rgba(239,68,68,.10);
  --cta-bg:#2554e8; --cta-hover:#1b44cc; --cta-txt:#ffffff;
  --pre-bg:#eef3fb; --pre-line:rgba(15,35,75,.11);
  --glass:rgba(255,255,255,.90);
  --sh1:0 6px 24px rgba(18,32,64,.07);
  --sh2:0 16px 40px rgba(18,32,64,.13);
  --scroll-thumb:rgba(15,35,75,.18); --scroll-hover:rgba(15,35,75,.30);
}
[data-theme="dark"]{
  --bg:#0d121b; --panel:#131a26; --surface:#182130; --surface2:#1f2b3d; --surface3:#28374e;
  --line:rgba(186,214,255,.08); --line2:rgba(186,214,255,.15);
  --txt:#eef4ff; --muted:#94a6c2; --dim:#7c8fab;
  --accent:#5c8aff; --accent-hover:#759dff; --accent-bg:rgba(92,138,255,.15);
  --cyan:#38bdf8; --violet:#9488ff;
  --ok:#34d399; --ok-txt:#34d399; --warn:#fbbf24; --danger:#f87171; --danger-txt:#fca5a5;
  --accent-ink:#c7dbff; --cyan-ink:#7dd3fc; --violet-ink:#d4ceff; --temp-ink:#5eead4;
  --warn-ink:#fde68a; --warn-bg:rgba(251,191,36,.15);
  --ok-bg:rgba(52,211,153,.14); --danger-bg:rgba(248,113,113,.15);
  --cta-bg:#2554e8; --cta-hover:#3563f6; --cta-txt:#ffffff;
  --pre-bg:#0a0f17; --pre-line:rgba(186,214,255,.13);
  --glass:rgba(19,26,38,.90);
  --sh1:0 8px 28px rgba(0,0,0,.40);
  --sh2:0 18px 46px rgba(0,0,0,.58);
  --scroll-thumb:rgba(186,214,255,.18); --scroll-hover:rgba(186,214,255,.30);
}

*{margin:0;padding:0;box-sizing:border-box}
html,body{width:100%;height:100%;overflow:hidden}
body{
  font-family:system-ui,"Segoe UI Variable Text","Segoe UI","Microsoft YaHei UI",sans-serif;
  background:var(--bg);
  color:var(--txt);
  -webkit-font-smoothing:antialiased;
  user-select:none;
  display:flex;
  flex-direction:column;
}
button,input,select,textarea{font-family:inherit;color:inherit}
.num{font-variant-numeric:tabular-nums}
svg.ic{width:15px;height:15px;stroke:currentColor;stroke-width:1.65;fill:none;stroke-linecap:round;stroke-linejoin:round;flex:none;display:block}
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--scroll-thumb);border-radius:3px}
::-webkit-scrollbar-thumb:hover{background:var(--scroll-hover)}

/* ================= Top Control Bar ================= */
.topbar{
  flex:0 0 50px;
  min-height:50px;
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:10px;
  padding:0 14px;
  background:var(--panel);
  border-bottom:1px solid var(--line);
  z-index:25;
}
body[data-embed="1"] .topbar{
  flex:0 0 46px;
  min-height:46px;
  padding:0 12px;
}
body[data-embed="1"] .brand,
body[data-embed="1"] #themeBtn{
  display:none;
}
.tb-left{
  display:flex;
  align-items:center;
  gap:10px;
  min-width:0;
  flex:0 1 auto;
}
.brand{
  display:inline-flex;
  align-items:center;
  gap:7px;
  white-space:nowrap;
  padding-right:4px;
}
.brand svg.ic{width:18px;height:18px;color:var(--accent)}
.brand-title{font-size:13.5px;font-weight:700;letter-spacing:.4px;color:var(--txt)}
.stats-strip{
  display:flex;
  align-items:center;
  gap:6px;
  flex-wrap:nowrap;
  font-variant-numeric:tabular-nums;
}
.stat-pill{
  display:inline-flex;
  align-items:center;
  gap:5px;
  height:25px;
  padding:0 9px;
  border-radius:999px;
  background:var(--surface);
  border:1px solid var(--line2);
  font-size:11.5px;
  font-weight:500;
  color:var(--muted);
  white-space:nowrap;
}
.stat-pill b{color:var(--txt);font-weight:700}
.stat-dot{width:6px;height:6px;border-radius:50%;flex:none}
.stat-dot.d-act{background:var(--ok)}
.stat-dot.d-hard{background:var(--accent)}
.stat-dot.d-pin{background:var(--warn)}
.stat-dot.d-dead{background:var(--muted)}

.tb-mid{
  display:flex;
  align-items:center;
  justify-content:center;
  flex:0 0 auto;
}
.mode-seg{
  display:inline-flex;
  align-items:center;
  gap:2px;
  padding:3px;
  border-radius:10px;
  background:var(--surface2);
  border:1px solid var(--line2);
}
.mode-btn{
  display:inline-flex;
  align-items:center;
  gap:6px;
  height:28px;
  padding:0 11px;
  border:none;
  border-radius:7px;
  background:transparent;
  color:var(--muted);
  font-size:12px;
  font-weight:600;
  cursor:pointer;
  white-space:nowrap;
  transition:background .15s,color .15s,box-shadow .15s;
}
[data-theme="dark"] .mode-btn{color:#b8c8e0}
.mode-btn:hover{color:var(--txt)}
.mode-btn.on{
  background:var(--panel);
  color:var(--accent-ink);
  box-shadow:0 1px 4px rgba(15,35,75,.09);
}
[data-theme="dark"] .mode-btn.on{
  background:var(--surface3);
  color:#ffffff;
  box-shadow:0 1px 6px rgba(0,0,0,.35);
}
.shadow-cnt{
  display:none;
  align-items:center;
  justify-content:center;
  min-width:17px;
  height:17px;
  padding:0 5px;
  border-radius:999px;
  background:var(--warn-bg);
  color:var(--warn-ink);
  font-size:10.5px;
  font-weight:700;
  font-variant-numeric:tabular-nums;
}
.shadow-cnt.show{display:inline-flex}

.tb-right{
  display:flex;
  align-items:center;
  gap:7px;
  flex:0 1 auto;
  min-width:0;
}
.search-wrap{
  position:relative;
  display:flex;
  align-items:center;
  width:190px;
  min-width:125px;
}
.search-wrap svg.s-ic{
  position:absolute;
  left:9px;
  width:14px;
  height:14px;
  color:var(--muted);
  pointer-events:none;
}
#searchInput{
  width:100%;
  height:31px;
  padding:0 26px 0 29px;
  border-radius:8px;
  border:1px solid var(--line2);
  background:var(--surface);
  color:var(--txt);
  font-size:12px;
  outline:none;
  transition:border-color .15s,background .15s,box-shadow .15s;
}
#searchInput::placeholder{color:var(--muted)}
#searchInput:focus{
  background:var(--panel);
  border-color:var(--accent);
  box-shadow:0 0 0 3px var(--accent-bg);
}
#searchClear{
  position:absolute;
  right:5px;
  width:20px;
  height:20px;
  border:none;
  border-radius:5px;
  background:transparent;
  color:var(--muted);
  display:none;
  align-items:center;
  justify-content:center;
  cursor:pointer;
}
#searchClear.show{display:inline-flex}
#searchClear:hover{color:var(--txt);background:var(--surface2)}

.btn{
  display:inline-flex;
  align-items:center;
  justify-content:center;
  gap:5px;
  height:31px;
  padding:0 11px;
  border-radius:8px;
  border:1px solid var(--line2);
  background:var(--panel);
  color:var(--txt);
  font-size:12px;
  font-weight:600;
  cursor:pointer;
  white-space:nowrap;
  transition:background .15s,border-color .15s,color .15s,transform .1s;
}
.btn:hover{background:var(--surface2);border-color:var(--accent)}
.btn:active{transform:translateY(1px)}
.btn-primary{
  background:var(--cta-bg);
  border-color:var(--cta-bg);
  color:var(--cta-txt);
}
.btn-primary:hover{
  background:var(--cta-hover);
  border-color:var(--cta-hover);
  color:var(--cta-txt);
}
.btn-icon{
  width:31px;
  padding:0;
}
#rf.spinning svg{animation:spin .55s linear}
@keyframes spin{to{transform:rotate(360deg)}}

/* ================= Quick "+ 记一条" Inline Bar ================= */
.add-drawer{
  display:none;
  flex:0 0 auto;
  background:var(--panel);
  border-bottom:1px solid var(--line2);
  padding:10px 14px;
  box-shadow:var(--sh1);
  z-index:22;
}
.add-drawer.open{display:block}
.add-row{
  display:flex;
  align-items:center;
  gap:8px;
  flex-wrap:wrap;
  max-width:1220px;
  margin:0 auto;
}
.add-label{
  display:inline-flex;
  align-items:center;
  gap:6px;
  font-size:12px;
  font-weight:700;
  color:var(--txt);
  white-space:nowrap;
}
.add-label svg.ic{color:var(--accent)}
.kind-seg{
  display:inline-flex;
  align-items:center;
  gap:3px;
  padding:2px;
  border-radius:8px;
  background:var(--surface2);
  border:1px solid var(--line2);
}
.kind-opt{
  height:26px;
  padding:0 9px;
  border:none;
  border-radius:6px;
  background:transparent;
  color:var(--muted);
  font-size:11.5px;
  font-weight:600;
  cursor:pointer;
}
[data-theme="dark"] .kind-opt{color:#b8c8e0}
.kind-opt.on{
  background:var(--panel);
  color:var(--accent-ink);
  box-shadow:0 1px 3px rgba(15,35,75,.08);
}
[data-theme="dark"] .kind-opt.on{
  background:var(--surface3);
  color:#ffffff;
}
#addInput{
  flex:1 1 240px;
  height:32px;
  padding:0 11px;
  border-radius:8px;
  border:1px solid var(--line2);
  background:var(--surface);
  color:var(--txt);
  font-size:12.5px;
  outline:none;
}
#addInput::placeholder{color:var(--muted)}
#addInput:focus{
  background:var(--panel);
  border-color:var(--accent);
  box-shadow:0 0 0 3px var(--accent-bg);
}
.add-hint{
  font-size:11.5px;
  color:var(--muted);
  margin-left:2px;
}

/* ================= Stage & Dual Views ================= */
.stage{
  flex:1 1 auto;
  position:relative;
  width:100%;
  min-height:0;
  overflow:hidden;
}
.view-pane{
  position:absolute;
  inset:0;
  display:none;
}
.view-pane.on{display:block}

/* -------- View A: Constellation Graph -------- */
#cv{
  display:block;
  width:100%;
  height:100%;
  cursor:grab;
}
#cv.grabbing{cursor:grabbing}

.graph-dock-left{
  position:absolute;
  left:14px;
  bottom:12px;
  z-index:12;
  display:flex;
  flex-direction:column;
  gap:7px;
  max-width:calc(100% - 230px);
  pointer-events:none;
}
.leg{
  display:inline-flex;
  align-items:center;
  gap:11px;
  flex-wrap:wrap;
  padding:5px 11px;
  border-radius:999px;
  background:var(--glass);
  border:1px solid var(--line2);
  box-shadow:var(--sh1);
  font-size:11px;
  font-weight:500;
  color:var(--muted);
  width:fit-content;
  pointer-events:auto;
}
.leg i{font-style:normal;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.leg .d{width:8px;height:8px;border-radius:50%;flex:none}
.leg .d-hub{background:var(--accent);box-shadow:0 0 0 2px var(--panel),0 0 0 3.5px var(--accent)}
.leg .d-hard{background:#2554e8}
[data-theme="dark"] .leg .d-hard{background:#eef4ff;box-shadow:0 0 6px #5c8aff}
.leg .d-gen{background:var(--cyan)}
.leg .d-note{background:var(--violet)}
.leg .d-temp{background:#0d9488}
[data-theme="dark"] .leg .d-temp{background:#2dd4bf}
.leg .d-pin{background:transparent;border:2px solid var(--warn)}
.leg .d-dead{background:transparent;border:1.6px dashed var(--muted)}

.chips{
  display:flex;
  align-items:center;
  gap:5px;
  flex-wrap:wrap;
  pointer-events:auto;
}
.chip-btn{
  cursor:pointer;
  height:27px;
  padding:0 11px;
  border-radius:999px;
  border:1px solid var(--line2);
  background:var(--glass);
  color:var(--muted);
  font-size:11.5px;
  font-weight:600;
  box-shadow:var(--sh1);
  transition:all .15s;
}
.chip-btn:hover{color:var(--txt);border-color:var(--accent)}
.chip-btn.on{
  background:var(--cta-bg);
  border-color:var(--cta-bg);
  color:#ffffff;
}

.zoom-bar{
  position:absolute;
  right:14px;
  bottom:12px;
  z-index:12;
  display:inline-flex;
  align-items:center;
  gap:3px;
  padding:4px;
  border-radius:10px;
  background:var(--glass);
  border:1px solid var(--line2);
  box-shadow:var(--sh1);
  transition:right .2s ease;
}
.zoom-bar.shifted{right:334px}
.z-btn{
  display:inline-flex;
  align-items:center;
  justify-content:center;
  gap:4px;
  height:27px;
  min-width:27px;
  padding:0 7px;
  border:none;
  border-radius:7px;
  background:transparent;
  color:var(--txt);
  font-size:12px;
  font-weight:600;
  cursor:pointer;
  transition:background .14s,color .14s;
}
.z-btn:hover{background:var(--surface2);color:var(--accent-ink)}
[data-theme="dark"] .z-btn:hover{color:#ffffff}
.z-val{
  min-width:44px;
  text-align:center;
  font-size:11.5px;
  font-weight:600;
  color:var(--muted);
  font-variant-numeric:tabular-nums;
  cursor:pointer;
}
.z-sep{width:1px;height:15px;background:var(--line2);margin:0 2px}

/* Hover Tooltip */
.tip{
  position:fixed;
  z-index:30;
  pointer-events:none;
  display:none;
  max-width:290px;
  background:var(--panel);
  border:1px solid var(--line2);
  border-radius:10px;
  padding:9px 12px;
  font-size:12px;
  line-height:1.55;
  color:var(--muted);
  box-shadow:var(--sh2);
}
.tip b{color:var(--txt);font-weight:600;display:block;margin-bottom:3px;word-break:break-word}

/* Right Slide-In Node Inspector (#panel, 310px) */
.panel{
  position:absolute;
  top:10px;
  right:12px;
  width:310px;
  max-height:calc(100% - 20px);
  overflow-y:auto;
  z-index:18;
  display:none;
  background:var(--panel);
  border:1px solid var(--line2);
  border-radius:14px;
  padding:10px 13px;
  font-size:12px;
  line-height:1.48;
  color:var(--muted);
  box-shadow:var(--sh2);
}
.panel.open{display:block}
.p-head{
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:6px;
  margin-bottom:5px;
}
.p-badges{display:flex;align-items:center;gap:4px;flex-wrap:wrap;min-width:0}
.p-head-acts{display:inline-flex;align-items:center;gap:5px;flex:none}
.p-edit-trig{
  height:23px;
  padding:0 8px;
  border-radius:6px;
  border:1px solid var(--line2);
  background:var(--surface);
  color:var(--txt);
  font-size:11px;
  font-weight:600;
  display:inline-flex;
  align-items:center;
  gap:4px;
  cursor:pointer;
  transition:all .14s;
}
.p-edit-trig:hover{border-color:var(--accent);color:var(--accent-ink);background:var(--accent-bg)}
[data-theme="dark"] .p-edit-trig:hover{color:#ffffff}
.p-edit-trig.on{background:var(--accent-bg);border-color:var(--accent);color:var(--accent-ink)}
.p-close{
  width:24px;
  height:24px;
  border:1px solid transparent;
  border-radius:7px;
  background:transparent;
  color:var(--muted);
  display:inline-flex;
  align-items:center;
  justify-content:center;
  cursor:pointer;
  flex:none;
}
.p-close:hover{background:var(--surface2);color:var(--txt);border-color:var(--line2)}
.panel h3{
  font-size:13.5px;
  font-weight:700;
  color:var(--txt);
  line-height:1.4;
  margin-bottom:6px;
  user-select:text;
  word-break:break-word;
}
.p-edit-bar{
  display:none;
  align-items:center;
  gap:5px;
  margin-bottom:6px;
}
.p-edit-bar.open{display:flex}
.p-edit-inp{
  flex:1 1 auto;
  min-width:0;
  height:27px;
  padding:0 8px;
  border-radius:7px;
  border:1px solid var(--accent);
  background:var(--surface);
  color:var(--txt);
  font-size:12px;
  outline:none;
  box-shadow:0 0 0 2px var(--accent-bg);
}
.p-edit-inp:focus{background:var(--panel)}
.op-btn.op-save{
  background:var(--cta-bg);
  border-color:var(--cta-bg);
  color:var(--cta-txt);
  padding:0 9px;
}
.op-btn.op-save:hover{
  background:var(--cta-hover);
  border-color:var(--cta-hover);
  color:var(--cta-txt);
}
.p-quote{
  display:flex;
  align-items:baseline;
  gap:6px;
  padding:4px 8px;
  margin-bottom:6px;
  border-left:2.5px solid var(--accent);
  border-radius:0 7px 7px 0;
  background:var(--surface);
  font-size:11.5px;
  line-height:1.36;
}
.pq-lbl{
  font-size:10.5px;
  font-weight:700;
  color:var(--accent-ink);
  flex:none;
}
.pq-txt{
  color:var(--muted);
  user-select:text;
  word-break:break-word;
  overflow:hidden;
  display:-webkit-box;
  -webkit-line-clamp:2;
  -webkit-box-orient:vertical;
}
.meter-box{
  background:var(--surface);
  border:1px solid var(--line);
  border-radius:9px;
  padding:6px 9px;
  margin-bottom:6px;
  display:flex;
  flex-direction:column;
  gap:4px;
}
.meter-row{display:flex;flex-direction:column;gap:3px}
.meter-lbl{
  display:flex;
  justify-content:space-between;
  font-size:11px;
  font-weight:600;
  color:var(--muted);
  font-variant-numeric:tabular-nums;
}
.meter-lbl b{color:var(--txt)}
.meter-track{
  width:100%;
  height:5px;
  border-radius:999px;
  background:var(--surface3);
  overflow:hidden;
}
.meter-fill{
  height:100%;
  border-radius:999px;
  background:linear-gradient(90deg,var(--accent),var(--cyan));
}
.meter-fill.m-detail{background:linear-gradient(90deg,var(--violet),var(--cyan))}
.meter-fill.m-pin{background:linear-gradient(90deg,var(--warn),var(--accent))}

.p-rows{
  border-top:1px solid var(--line);
  margin-bottom:6px;
}
.p-row{
  display:flex;
  justify-content:space-between;
  align-items:baseline;
  gap:8px;
  padding:3.2px 0;
  border-bottom:1px solid var(--line);
  font-size:11.5px;
  line-height:1.34;
  font-variant-numeric:tabular-nums;
}
.p-row span:first-child{color:var(--muted);flex:none}
.p-row span:last-child{color:var(--txt);font-weight:500;text-align:right;word-break:break-word}
.link-jump{
  border:none;
  background:none;
  color:var(--accent-ink);
  font-size:11.5px;
  font-weight:600;
  cursor:pointer;
  text-decoration:underline;
  padding:0;
  text-align:right;
}

.ops-group{
  display:flex;
  flex-direction:column;
  gap:4px;
  margin-top:5px;
}
.ops-sub{font-size:11px;font-weight:700;color:var(--muted);letter-spacing:.4px;margin:2px 0 0}
.ops{display:flex;gap:5px;flex-wrap:wrap}
.op-btn{
  cursor:pointer;
  height:26px;
  padding:0 9px;
  border-radius:7px;
  border:1px solid var(--line2);
  background:var(--surface);
  color:var(--txt);
  font-size:11.5px;
  font-weight:600;
  display:inline-flex;
  align-items:center;
  gap:4px;
  transition:all .14s;
}
.op-btn:hover{border-color:var(--accent);color:var(--accent-ink);background:var(--accent-bg)}
[data-theme="dark"] .op-btn:hover{color:#ffffff}
.op-btn.on{
  background:var(--accent-bg);
  border-color:var(--accent);
  color:var(--accent-ink);
}
.op-btn.op-pin.pinned{
  background:var(--warn-bg);
  border-color:var(--warn);
  color:var(--warn-ink);
}
.op-btn.op-danger{
  color:var(--danger-txt);
  border-color:rgba(239,68,68,.28);
  background:var(--danger-bg);
}
.op-btn.op-danger:hover{border-color:var(--danger)}
.op-btn.op-ok{
  color:var(--ok-txt);
  border-color:rgba(16,185,129,.32);
  background:var(--ok-bg);
}
.hub-list{
  display:flex;
  flex-direction:column;
  gap:5px;
  margin-top:6px;
}
.hub-item{
  text-align:left;
  padding:7px 9px;
  border-radius:8px;
  border:1px solid var(--line);
  background:var(--surface);
  color:var(--txt);
  font-size:12px;
  cursor:pointer;
  transition:border-color .14s,background .14s;
}
.hub-item:hover{border-color:var(--accent);background:var(--accent-bg)}

/* Badges */
.bdg{
  display:inline-flex;
  align-items:center;
  gap:4px;
  height:21px;
  padding:0 8px;
  border-radius:999px;
  font-size:11px;
  font-weight:700;
  white-space:nowrap;
}
.bdg-hard{background:var(--accent-bg);color:var(--accent-ink)}
.bdg-general{background:rgba(2,132,199,.12);color:var(--cyan-ink)}
[data-theme="dark"] .bdg-general{background:rgba(56,189,248,.16)}
.bdg-note{background:rgba(109,94,252,.12);color:var(--violet-ink)}
[data-theme="dark"] .bdg-note{background:rgba(148,136,255,.18)}
.bdg-temp{background:rgba(15,118,110,.11);color:var(--temp-ink)}
[data-theme="dark"] .bdg-temp{background:rgba(45,212,191,.16)}
.bdg-hub{background:var(--accent-bg);color:var(--accent-ink)}
.bdg-pin{background:var(--warn-bg);color:var(--warn-ink)}
.bdg-dead{background:var(--surface2);color:var(--muted)}
[data-theme="dark"] .bdg-dead{color:#cbd5e1}
.bdg-ok{background:var(--ok-bg);color:var(--ok-txt)}

/* Empty State */
.empty{
  position:absolute;
  inset:0;
  display:none;
  flex-direction:column;
  gap:10px;
  align-items:center;
  justify-content:center;
  z-index:8;
  pointer-events:none;
}
.empty.show{display:flex}
.empty-card{
  pointer-events:auto;
  max-width:420px;
  text-align:center;
  background:var(--panel);
  border:1px solid var(--line2);
  border-radius:16px;
  padding:26px 28px;
  box-shadow:var(--sh1);
}
.empty-ic{
  width:42px;
  height:42px;
  margin:0 auto 10px;
  border-radius:12px;
  background:var(--accent-bg);
  color:var(--accent);
  display:flex;
  align-items:center;
  justify-content:center;
}
.empty-ic svg.ic{width:22px;height:22px}
.empty-card h4{font-size:15px;font-weight:700;color:var(--txt);margin-bottom:6px}
.empty-card p{font-size:12.5px;color:var(--muted);line-height:1.6;margin-bottom:14px}

/* -------- View B: Structured Ledger & Injected Card -------- */
.ledger-scroll{
  width:100%;
  height:100%;
  overflow-y:auto;
  padding:11px 16px 24px;
}
.ledger-inner{
  max-width:1200px;
  margin:0 auto;
  display:flex;
  flex-direction:column;
  gap:10px;
}
.sec-card{
  background:var(--panel);
  border:1px solid var(--line2);
  border-radius:13px;
  padding:11px 15px;
  box-shadow:var(--sh1);
}
.sec-head{
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:10px;
  flex-wrap:wrap;
  margin-bottom:8px;
}
.sec-title-wrap{
  display:flex;
  align-items:center;
  gap:8px;
  flex-wrap:wrap;
}
.sec-ic{
  width:28px;
  height:28px;
  border-radius:8px;
  background:var(--accent-bg);
  color:var(--accent);
  display:inline-flex;
  align-items:center;
  justify-content:center;
}
.sec-title{font-size:13.5px;font-weight:700;color:var(--txt)}
.sec-sub{font-size:11.5px;color:var(--muted)}
.sec-right{display:flex;align-items:center;gap:7px;flex-wrap:wrap}

.prompt-box{
  background:var(--pre-bg);
  border:1px solid var(--pre-line);
  border-radius:9px;
  padding:8px 12px;
  font-size:12px;
  line-height:1.55;
  color:var(--txt);
  user-select:text;
  word-break:break-word;
}
.prompt-clauses{
  display:flex;
  flex-wrap:wrap;
  gap:5px;
  margin-top:6px;
  max-height:26px;
  overflow:hidden;
}
.clause-chip{
  display:inline-flex;
  align-items:center;
  height:23px;
  padding:0 8px;
  border-radius:6px;
  background:var(--surface);
  border:1px solid var(--line2);
  font-size:11px;
  color:var(--txt);
  white-space:nowrap;
}

/* Shadow Queue Card */
#shadowCard{
  display:none;
  border-color:rgba(217,119,6,.32);
}
#shadowCard.show{display:block}
.shadow-list{
  display:flex;
  flex-direction:column;
  gap:6px;
}
.shadow-row{
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:10px;
  padding:7px 11px;
  border-radius:9px;
  background:var(--surface);
  border:1px solid var(--line);
}
.shadow-main{
  display:flex;
  align-items:center;
  gap:7px;
  flex-wrap:wrap;
  min-width:0;
}
.shadow-txt{font-size:12.5px;font-weight:600;color:var(--txt);user-select:text}
.shadow-sim{font-size:11px;color:var(--muted)}

/* Ledger Table / Rows */
.ledger-bar{
  display:flex;
  align-items:center;
  justify-content:space-between;
  gap:8px;
  flex-wrap:wrap;
  margin-bottom:8px;
}
.l-chips{display:flex;gap:5px;flex-wrap:wrap}
.l-chip{
  cursor:pointer;
  height:25px;
  padding:0 9px;
  border-radius:999px;
  border:1px solid var(--line2);
  background:var(--surface);
  color:var(--muted);
  font-size:11px;
  font-weight:600;
}
[data-theme="dark"] .l-chip{color:#b8c8e0}
.l-chip:hover{color:var(--txt);border-color:var(--accent)}
.l-chip.on{background:var(--cta-bg);border-color:var(--cta-bg);color:#ffffff}

.sort-seg{
  display:inline-flex;
  gap:2px;
  padding:2px;
  border-radius:8px;
  background:var(--surface2);
  border:1px solid var(--line2);
}
.sort-btn{
  height:24px;
  padding:0 9px;
  border:none;
  border-radius:6px;
  background:transparent;
  color:var(--muted);
  font-size:11.5px;
  font-weight:600;
  cursor:pointer;
}
[data-theme="dark"] .sort-btn{color:#b8c8e0}
.sort-btn.on{background:var(--panel);color:var(--accent-ink)}
[data-theme="dark"] .sort-btn.on{background:var(--surface3);color:#ffffff}

.ledger-list{
  display:flex;
  flex-direction:column;
  gap:6px;
}
.l-row{
  display:grid;
  grid-template-columns:minmax(220px,1.8fr) minmax(115px,.8fr) 120px 115px auto;
  align-items:center;
  gap:10px;
  padding:8.5px 12px;
  border-radius:10px;
  background:var(--surface);
  border:1px solid var(--line);
  transition:border-color .14s,background .14s;
}
.l-row:hover{border-color:var(--line2);background:var(--panel)}
.l-row.is-dead{opacity:.76}
.l-main{min-width:0}
.l-text{
  font-size:13px;
  font-weight:600;
  color:var(--txt);
  line-height:1.5;
  user-select:text;
  word-break:break-word;
}
.l-row.is-dead .l-text{text-decoration:line-through;color:var(--muted)}
.l-sub,.l-meta{
  font-size:11.5px;
  color:var(--muted);
  margin-top:2px;
  line-height:1.42;
  font-variant-numeric:tabular-nums;
  word-break:break-word;
}
.l-quote{color:var(--muted);user-select:text}
.l-edit-bar{
  display:flex;
  align-items:center;
  gap:6px;
  margin-top:6px;
  max-width:520px;
}
.l-tags{display:flex;align-items:center;gap:5px;flex-wrap:wrap}
.topic-tag{
  font-size:11px;
  font-weight:600;
  color:var(--muted);
  padding:2px 7px;
  border-radius:6px;
  background:var(--surface2);
}
[data-theme="dark"] .topic-tag{color:#cbd5e1}
.l-score{display:flex;flex-direction:column;gap:4px;font-variant-numeric:tabular-nums}
.l-score-top{display:flex;justify-content:space-between;font-size:11.5px;color:var(--muted)}
.l-score-top b{color:var(--txt)}
.l-time{font-size:11.5px;color:var(--muted);line-height:1.5;font-variant-numeric:tabular-nums}
.l-ops{display:flex;align-items:center;justify-content:flex-end;gap:5px;flex-wrap:wrap}

/* Toast */
.toast{
  position:fixed;
  left:50%;
  bottom:18px;
  transform:translateX(-50%) translateY(14px);
  opacity:0;
  pointer-events:none;
  z-index:60;
  padding:7px 15px;
  border-radius:999px;
  background:var(--txt);
  color:var(--panel);
  font-size:12px;
  font-weight:600;
  box-shadow:var(--sh2);
  transition:opacity .18s,transform .18s;
}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}

@media (max-width:960px){
  .stat-pill.hide-sm{display:none}
  .l-row{grid-template-columns:1fr auto;gap:8px}
  .l-score,.l-time{display:none}
}
</style>
</head>
<body data-theme="light">

<!-- Top Floating/Docked Control Bar -->
<header class="topbar" id="topbar">
  <div class="tb-left">
    <div class="brand">
      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
        <circle cx="12" cy="12" r="3.2"/>
        <circle cx="5" cy="7" r="1.8"/>
        <circle cx="19" cy="6.5" r="1.8"/>
        <circle cx="18.5" cy="17.5" r="1.8"/>
        <circle cx="5.5" cy="17.5" r="1.8"/>
        <path d="M7 8.2L9.5 10.2M14.6 10.2L17.2 7.8M14.5 13.8L17 16.2M9.5 13.8L7 16.2"/>
      </svg>
      <span class="brand-title">识海 · 记忆星图</span>
    </div>
    <select id="nsSelect" title="切换命名空间" aria-label="命名空间" style="display:none;height:26px;padding:0 8px;border-radius:7px;border:1px solid var(--line2);background:var(--surface);color:var(--txt);font-size:11.5px;font-weight:600;outline:none;cursor:pointer"></select>
    <div class="stats-strip" id="stats" aria-live="polite">
      <span class="stat-pill"><span class="stat-dot d-act"></span>活跃 <b id="stAct">0</b></span>
      <span class="stat-pill"><span class="stat-dot d-hard"></span>硬事实 <b id="stHard">0</b></span>
      <span class="stat-pill hide-sm"><span class="stat-dot d-pin"></span>钉住 <b id="stPin">0</b></span>
      <span class="stat-pill hide-sm"><span class="stat-dot d-dead"></span>消亡 <b id="stDead">0</b></span>
    </div>
  </div>

  <div class="tb-mid">
    <div class="mode-seg" role="tablist" aria-label="识海视图切换">
      <button type="button" class="mode-btn on" id="modeGraph" data-mode="graph" role="tab" aria-selected="true">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="12" cy="12" r="2.6"/><circle cx="5.5" cy="6.5" r="1.7"/><circle cx="18.5" cy="7.5" r="1.7"/><circle cx="16.5" cy="18" r="1.7"/>
          <path d="M7 7.8l3.2 2.6M14.2 10.7l2.8-2M13.2 14.3l2.3 2.4"/>
        </svg>
        <span>星图视图</span>
      </button>
      <button type="button" class="mode-btn" id="modeLedger" data-mode="ledger" role="tab" aria-selected="false">
        <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
          <rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8 9h8M8 13h8M8 17h5"/>
        </svg>
        <span>档案与注入卡</span>
        <span class="shadow-cnt" id="shadowBadge">0</span>
      </button>
    </div>
  </div>

  <div class="tb-right">
    <div class="search-wrap">
      <svg class="ic s-ic" viewBox="0 0 24 24" aria-hidden="true">
        <circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.2 4.2"/>
      </svg>
      <input id="searchInput" type="text" placeholder="搜索记忆或主题…" autocomplete="off" aria-label="搜索记忆或主题">
      <button type="button" id="searchClear" title="清空搜索" aria-label="清空搜索">
        <svg class="ic" viewBox="0 0 24 24" style="width:13px;height:13px"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </div>
    <button type="button" class="btn btn-primary" id="btnAdd" title="手动写入一条长期记忆">
      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
      <span>记一条</span>
    </button>
    <button type="button" class="btn btn-icon" id="rf" title="刷新星图与档案" aria-label="刷新">
      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M20 11a8 8 0 1 0 2 5.3"/><path d="M20 4v7h-7"/>
      </svg>
    </button>
    <button type="button" class="btn btn-icon" id="themeBtn" title="切换冰川浅色 / 深空暗色" aria-label="切换主题">
      <svg class="ic" id="themeIc" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M21 12.8A8.5 8.5 0 1 1 11.2 3a6.8 6.8 0 0 0 9.8 9.8z"/>
      </svg>
    </button>
  </div>
</header>

<!-- Inline Quick Add Memory Bar -->
<section class="add-drawer" id="addDrawer" aria-label="新增记忆面板">
  <div class="add-row">
    <span class="add-label">
      <svg class="ic" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
      <span>写入识海</span>
    </span>
    <div class="kind-seg" id="addKindSeg" role="radiogroup" aria-label="记忆档位">
      <button type="button" class="kind-opt" data-k="hard">硬事实</button>
      <button type="button" class="kind-opt on" data-k="general">一般</button>
      <button type="button" class="kind-opt" data-k="note">笔记</button>
      <button type="button" class="kind-opt" data-k="temp">临时</button>
    </div>
    <input id="addInput" type="text" maxlength="120" placeholder="输入要记住的事实、偏好或约定（如：对海鲜过敏 / 常用主力语言是 Python）…" autocomplete="off">
    <button type="button" class="btn btn-primary" id="addSubmit">保存记忆</button>
    <button type="button" class="btn" id="addCancel">收起</button>
    <span class="add-hint" id="addHint">硬事实常驻注入卡；一般与临时按遗忘曲线自然演化</span>
  </div>
</section>

<!-- Main Dual-Mode Workspace Stage -->
<main class="stage" id="stage">
  <!-- View A: Force-Directed Constellation -->
  <section class="view-pane on" id="graphView" aria-label="记忆星图视图">
    <canvas id="cv"></canvas>

    <div class="empty" id="graphEmpty">
      <div class="empty-card">
        <div class="empty-ic">
          <svg class="ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.2"/><circle cx="5.5" cy="7" r="1.8"/><circle cx="18.5" cy="7" r="1.8"/><circle cx="17.5" cy="17.5" r="1.8"/><path d="M7.2 8.2l3 2.3M14 10.5l3-2.2M13.5 14l2.6 2.3"/></svg>
        </div>
        <h4>识海尚无星点</h4>
        <p>通过对话、API/MCP 写入或点击上方「记一条」，第一颗长期记忆恒星就会在这里点亮。</p>
        <button type="button" class="btn btn-primary" id="emptyAddBtn">立即记入第一条记忆</button>
      </div>
    </div>

    <div class="graph-dock-left">
      <div class="leg" aria-label="星图图例">
        <i><span class="d d-hub"></span>主题枢纽</i>
        <i><span class="d d-hard"></span>硬事实</i>
        <i><span class="d d-gen"></span>一般</i>
        <i><span class="d d-note"></span>笔记</i>
        <i><span class="d d-temp"></span>临时</i>
        <i><span class="d d-pin"></span>钉住光环</i>
        <i><span class="d d-dead"></span>消亡</i>
      </div>
      <div class="chips" id="chips" role="toolbar" aria-label="记忆类别筛选"></div>
    </div>

    <div class="zoom-bar" id="zoomBar" role="toolbar" aria-label="星图缩放控制">
      <button type="button" class="z-btn" id="zOut" title="缩小星图" aria-label="缩小">
        <svg class="ic" viewBox="0 0 24 24" style="width:14px;height:14px"><path d="M6 12h12"/></svg>
      </button>
      <span class="z-val" id="zVal" title="点击重置缩放">100%</span>
      <button type="button" class="z-btn" id="zIn" title="放大星图" aria-label="放大">
        <svg class="ic" viewBox="0 0 24 24" style="width:14px;height:14px"><path d="M12 6v12M6 12h12"/></svg>
      </button>
      <span class="z-sep"></span>
      <button type="button" class="z-btn" id="zFit" title="居中归位全部可见星点">
        <svg class="ic" viewBox="0 0 24 24" style="width:14px;height:14px">
          <path d="M4 9V5h4M20 9V5h-4M4 15v4h4M20 15v4h-4"/><circle cx="12" cy="12" r="2"/>
        </svg>
        <span>居中归位</span>
      </button>
    </div>

    <aside class="panel" id="panel" aria-label="星点详情检视器"></aside>
  </section>

  <!-- View B: Structured Ledger & Injected Prompt Card -->
  <section class="view-pane" id="ledgerView" aria-label="档案与注入卡视图">
    <div class="ledger-scroll">
      <div class="ledger-inner">
        <!-- 1. Live Injected Memory Card Preview -->
        <article class="sec-card" id="cardSection">
          <div class="sec-head">
            <div class="sec-title-wrap">
              <span class="sec-ic">
                <svg class="ic" viewBox="0 0 24 24"><path d="M4 7a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V7z"/><path d="M8 9h8M8 13h6"/></svg>
              </span>
              <div>
                <div class="sec-title">当前对话注入卡预览</div>
                <div class="sec-sub">识海每轮对话实时按预算组装、注入大模型的精炼长期记忆上下文</div>
              </div>
            </div>
            <div class="sec-right">
              <span class="bdg bdg-ok" id="docBadge">
                <svg class="ic" viewBox="0 0 24 24" style="width:13px;height:13px"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>
                <span id="docText">事件流一致</span>
              </span>
              <span class="stat-pill num" id="healthMeta">事件 0 · 现行 0</span>
              <button type="button" class="btn" id="copyCardBtn">
                <svg class="ic" viewBox="0 0 24 24" style="width:14px;height:14px"><rect x="9" y="9" width="10" height="10" rx="2"/><path d="M5 15V7a2 2 0 0 1 2-2h8"/></svg>
                <span>复制注入卡</span>
              </button>
            </div>
          </div>
          <div class="prompt-box" id="cardBox">载入中…</div>
          <div class="prompt-clauses" id="cardClauses"></div>
        </article>

        <!-- 2. Pending Shadow Memory Candidates -->
        <article class="sec-card" id="shadowCard">
          <div class="sec-head">
            <div class="sec-title-wrap">
              <span class="sec-ic" style="background:var(--warn-bg);color:var(--warn-ink)">
                <svg class="ic" viewBox="0 0 24 24"><path d="M12 3l2.2 5.3L19.5 10l-5.3 2.2L12 17.5l-2.2-5.3L4.5 10l5.3-1.7L12 3z"/></svg>
              </span>
              <div>
                <div class="sec-title">待转正影子记忆 <span class="bdg bdg-pin num" id="shadowCountPill">0 条</span></div>
                <div class="sec-sub">离线抽取并通过门控的候选事实，确认后正式合入事件流</div>
              </div>
            </div>
            <div class="sec-right">
              <button type="button" class="btn btn-primary" id="approveAllBtn">全部转正已裁决项</button>
            </div>
          </div>
          <div class="shadow-list" id="shadowList"></div>
        </article>

        <!-- 3. Structured Memory Ledger -->
        <article class="sec-card">
          <div class="sec-head">
            <div class="sec-title-wrap">
              <span class="sec-ic">
                <svg class="ic" viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h10"/></svg>
              </span>
              <div>
                <div class="sec-title">结构化记忆档案 <span class="bdg bdg-hard num" id="ledgerCount">0 条</span></div>
                <div class="sec-sub">支持一键钉住免衰减、档位升降、墓碑作废与无损恢复</div>
              </div>
            </div>
            <div class="sec-right">
              <div class="sort-seg" id="sortSeg">
                <button type="button" class="sort-btn on" data-sort="score">按保持度</button>
                <button type="button" class="sort-btn" data-sort="recent">按最近激活</button>
              </div>
            </div>
          </div>
          <div class="ledger-bar">
            <div class="l-chips" id="ledgerChips"></div>
          </div>
          <div class="ledger-list" id="ledgerList"></div>
        </article>
      </div>
    </div>
  </section>
</main>

<div class="tip" id="tip"></div>
<div class="toast" id="toast"></div>

<script>
"use strict";
(function(){
  /* ---------- URL Query / Hash & Theme Sync ---------- */
  function parseParams(){
    var out={};
    function collect(raw){
      if(!raw)return;
      raw.replace(/^[?#]/,"").split("&").forEach(function(kv){
        if(!kv)return;
        var idx=kv.indexOf("=");
        var k=idx>=0?decodeURIComponent(kv.slice(0,idx)):decodeURIComponent(kv);
        var v=idx>=0?decodeURIComponent(kv.slice(idx+1)):"1";
        out[k]=v;
      });
    }
    collect(location.search);
    collect(location.hash);
    return out;
  }
  var PARAMS=parseParams();
  var curNs=(PARAMS.ns||"").trim();
  function apiUrl(p){
    if(!curNs)return p;
    return p+(p.indexOf("?")>=0?"&":"?")+"ns="+encodeURIComponent(curNs);
  }
  var IS_EMBED=PARAMS.embed==="1"||PARAMS.embed==="true";
  if(IS_EMBED){
    document.documentElement.setAttribute("data-embed","1");
    document.body.setAttribute("data-embed","1");
  }

  var curTheme="light";
  try{
    var saved=localStorage.getItem("shihai_mem_theme")||localStorage.getItem("aurin_mem_theme");
    if(saved==="dark"||saved==="light")curTheme=saved;
  }catch(_e){}
  if(PARAMS.theme==="dark"||PARAMS.theme==="light")curTheme=PARAMS.theme;

  function renderThemeIcon(){
    var ic=document.getElementById("themeIc");
    if(!ic)return;
    if(curTheme==="dark"){
      ic.innerHTML='<circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/>';
    }else{
      ic.innerHTML='<path d="M21 12.8A8.5 8.5 0 1 1 11.2 3a6.8 6.8 0 0 0 9.8 9.8z"/>';
    }
  }
  function setTheme(t,persist){
    if(t!=="dark"&&t!=="light")return;
    curTheme=t;
    document.documentElement.setAttribute("data-theme",t);
    document.body.setAttribute("data-theme",t);
    renderThemeIcon();
    if(persist){
      try{localStorage.setItem("shihai_mem_theme",t);}catch(_e){}
    }
    if(typeof draw==="function"&&W>0)draw();
  }
  setTheme(curTheme,false);

  /* ---------- Constants & State ---------- */
  var reduce=window.matchMedia&&window.matchMedia("(prefers-reduced-motion:reduce)").matches;
  var KIND_CN={hard:"硬事实",general:"一般",note:"笔记",temp:"临时",hub:"主题枢纽"};
  var SRC_CN={voice:"语音口令",console:"工作台直写",rule:"高精度规则",model:"影子转正",migrate:"旧档迁移",remote:"远程终端"};
  var VERDICT_CN={ADD:"新增 ADD",UPDATE:"补充 UPDATE",SUPERSEDE:"顶替 SUPERSEDE",NOOP:"提及巩固 NOOP",UNDECIDED:"待确认"};
  var TOPIC_PFX={"allergy:":"过敏·","skill:":"技术·","plan:":"日程·","arch:":"架构·","todo:":"待办·","device:":"设备·","pref:":"偏好·","event:":"事件·","work:":"工作·","health:":"健康·"};
  var TOPIC_EXACT={person:"称呼",birthday:"生日"};
  function humanTopic(s){
    if(!s)return"杂记";
    if(TOPIC_EXACT[s])return TOPIC_EXACT[s];
    var ks=Object.keys(TOPIC_PFX);
    for(var i=0;i<ks.length;i++){
      var k=ks[i];
      if(s.indexOf(k)===0)return TOPIC_PFX[k]+s.slice(k.length);
    }
    return s;
  }
  var FILTERS=[
    {k:"all",n:"全部"},
    {k:"hard",n:"硬事实"},
    {k:"general",n:"一般"},
    {k:"note",n:"笔记"},
    {k:"temp",n:"临时"},
    {k:"pinned",n:"钉住"},
    {k:"dead",n:"消亡"}
  ];
  var activeFilter="all";
  var curMode=PARAMS.mode==="ledger"?"ledger":"graph";
  var searchQ=(PARAMS.q||"").trim();
  var sortBy="score";
  var addKind="general";

  var G={nodes:[],edges:[],stats:{active:0,dead:0,pinned:0,by_kind:{}}};
  var OV={ok:true,health:{},doctor:{ok:true,issues:[]},card:"",shadow:[]};
  var byId={},supersededMap={};
  var initialSettled=false;
  var autoSelParam=PARAMS.sel||"";
  var autoEditParam=PARAMS.edit==="1"||PARAMS.edit==="true";
  var panelEditFid="";
  var ledgerEditFid="";

  /* ---------- Toast ---------- */
  var toastTimer=null;
  function toast(msg){
    var el=document.getElementById("toast");
    if(!el)return;
    el.textContent=msg;
    el.classList.add("show");
    if(toastTimer)clearTimeout(toastTimer);
    toastTimer=setTimeout(function(){el.classList.remove("show");},2100);
  }

  function esc(s){
    return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
  }
  function fmtDate(ts){
    if(!ts)return"—";
    try{
      var d=new Date(ts*1000);
      var y=d.getFullYear(),m=String(d.getMonth()+1).padStart(2,"0"),da=String(d.getDate()).padStart(2,"0");
      return y+"-"+m+"-"+da;
    }catch(_e){return"—";}
  }
  function fmtShort(ts){
    if(!ts)return"—";
    try{
      var d=new Date(ts*1000);
      return String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0");
    }catch(_e){return"—";}
  }

  /* ---------- Background Stars (Dark Mode Deterministic) ---------- */
  var BG_STARS=[];
  (function(){
    var s=13409;
    function rnd(){s=(s*16807)%2147483647;return(s-1)/2147483646;}
    for(var i=0;i<52;i++){
      BG_STARS.push({u:rnd(),v:rnd(),r:0.6+rnd()*1.1,a:0.10+rnd()*0.22});
    }
  })();

  /* ---------- Canvas & View Transform ---------- */
  var cv=document.getElementById("cv"),ctx=cv.getContext("2d");
  var W=0,H=0,DPR=Math.min(window.devicePixelRatio||1,2);
  var view={x:0,y:0,k:1};
  var drag=null,pan=null,hover=null,sel=null,moved=0,downPt=null;

  function resize(){
    var rect=cv.parentElement.getBoundingClientRect();
    W=Math.max(1,rect.width||innerWidth);
    H=Math.max(1,rect.height||(innerHeight-50));
    DPR=Math.min(window.devicePixelRatio||1,2);
    cv.width=Math.round(W*DPR);
    cv.height=Math.round(H*DPR);
    cv.style.width=W+"px";
    cv.style.height=H+"px";
    ctx.setTransform(DPR,0,0,DPR,0,0);
    draw();
  }
  addEventListener("resize",resize);

  function centerOffsetX(){
    var panelOpen=sel&&W>720;
    return panelOpen?(W-310)/2:W/2;
  }
  function centerOffsetY(){
    return Math.max(120,(H-36)/2);
  }
  function w2s(p){
    return{x:centerOffsetX()+(p.x-view.x)*view.k,y:centerOffsetY()+(p.y-view.y)*view.k};
  }
  function s2w(p){
    return{x:(p.x-centerOffsetX())/view.k+view.x,y:(p.y-centerOffsetY())/view.k+view.y};
  }
  function updateZoomLabel(){
    var zv=document.getElementById("zVal");
    if(zv)zv.textContent=Math.round(view.k*100)+"%";
  }

  function matchesFactFilter(n,flt){
    if(n.type==="hub")return true;
    if(flt==="all")return true;
    if(flt==="dead")return n.state!=="active";
    if(flt==="pinned")return n.state==="active"&&!!n.pinned;
    return n.state==="active"&&n.kind===flt;
  }
  function matchesSearch(n,q){
    if(!q)return true;
    var ql=q.toLowerCase();
    var t=(n.text||"").toLowerCase();
    var d=(n.disp||"").toLowerCase();
    var tp=(n.topic||"").toLowerCase();
    var hb=(n.hubLabel||"").toLowerCase();
    var qt=(n.quote||"").toLowerCase();
    return t.indexOf(ql)>=0||d.indexOf(ql)>=0||tp.indexOf(ql)>=0||hb.indexOf(ql)>=0||qt.indexOf(ql)>=0;
  }
  function visible(n){
    if(n.type==="hub"){
      if(activeFilter==="all")return true;
      return G.nodes.some(function(f){return f.type==="fact"&&f.hub===n.id&&matchesFactFilter(f,activeFilter);});
    }
    return matchesFactFilter(n,activeFilter);
  }

  function radiusOf(n){
    if(n.type==="hub")return 9.5;
    if(n.state!=="active")return 4.6;
    if(n.kind==="hard")return 6.8+Math.min(2.6,(n.score||0)*2.2);
    return 4.8+Math.min(5.2,(n.score||0)*5.2);
  }
  function nodePalette(n){
    var dark=curTheme==="dark";
    if(n.type==="hub"){
      return dark
        ?{fill:"#5c8aff",ring:"rgba(117,157,255,.52)",core:"#eef4ff",glow:"rgba(92,138,255,.45)"}
        :{fill:"#2554e8",ring:"rgba(59,108,246,.36)",core:"#ffffff",glow:"rgba(59,108,246,.22)"};
    }
    if(n.state!=="active"){
      return dark
        ?{fill:"#131a26",stroke:"#64748b",glow:"transparent"}
        :{fill:"#eef3f9",stroke:"#94a3b8",glow:"transparent"};
    }
    if(n.kind==="hard"){
      return dark
        ?{fill:"#eef4ff",ring:"#5c8aff",core:"#5c8aff",glow:"rgba(92,138,255,.55)"}
        :{fill:"#2554e8",ring:"rgba(37,84,232,.26)",core:"#ffffff",glow:"rgba(37,84,232,.26)"};
    }
    if(n.kind==="note"){
      return dark
        ?{fill:"#9488ff",glow:"rgba(148,136,255,.42)"}
        :{fill:"#6d5efc",glow:"rgba(109,94,252,.22)"};
    }
    if(n.kind==="temp"){
      return dark
        ?{fill:"#2dd4bf",glow:"rgba(45,212,191,.38)"}
        :{fill:"#0d9488",glow:"rgba(13,148,136,.20)"};
    }
    return dark
      ?{fill:"#38bdf8",glow:"rgba(56,189,248,.42)"}
      :{fill:"#0284c7",glow:"rgba(2,132,199,.22)"};
  }

  /* ---------- Deterministic Seed & Physics ---------- */
  function seedPositions(){
    var hubs=G.nodes.filter(function(n){return n.type==="hub";});
    var total=hubs.length;
    var innerCnt=total>6?Math.max(2,Math.floor(total*0.33)):0;
    hubs.forEach(function(h,i){
      if(h.x===undefined){
        if(total<=1){
          h.x=0;h.y=0;
        }else if(innerCnt>0&&i<innerCnt){
          var a1=-1.5708+(i/innerCnt)*6.28318;
          h.x=Math.cos(a1)*135;
          h.y=Math.sin(a1)*92;
        }else{
          var j=i-innerCnt,rem=Math.max(1,total-innerCnt);
          var a2=-1.25+(j/rem)*6.28318;
          var rx=total<=4?215:295;
          var ry=total<=4?142:190;
          h.x=Math.cos(a2)*rx;
          h.y=Math.sin(a2)*ry;
        }
        h.vx=0;h.vy=0;
      }
    });
    var hubIdx={};
    G.nodes.forEach(function(n){
      if(n.type==="fact"&&n.x===undefined){
        var h=byId[n.hub]||{x:0,y:0};
        var k=(hubIdx[n.hub]||0);
        hubIdx[n.hub]=k+1;
        var ang=k*2.39996+0.4;
        var dist=76+(k%4)*24+(n.state!=="active"?52:0);
        n.x=h.x+Math.cos(ang)*dist*1.24;
        n.y=h.y+Math.sin(ang)*dist*0.92;
        n.vx=0;n.vy=0;
      }
    });
  }

  function physicsStep(orbitOn){
    var ns=G.nodes,i,j,a,b,dx,dy,d2,d,f;
    for(i=0;i<ns.length;i++){
      for(j=i+1;j<ns.length;j++){
        a=ns[i];b=ns[j];
        dx=a.x-b.x;dy=(a.y-b.y)*1.28;
        d2=dx*dx+dy*dy+55;
        var rep=(a.type==="hub"&&b.type==="hub")?4100:2250;
        f=Math.min(rep/d2,2.3);
        d=Math.sqrt(d2);
        var fx=(a.x-b.x)/d*f,fy=(a.y-b.y)/d*f;
        if(!a.fixed){a.vx+=fx;a.vy+=fy;}
        if(!b.fixed){b.vx-=fx;b.vy-=fy;}
      }
    }
    for(i=0;i<G.edges.length;i++){
      var e=G.edges[i];
      if(e.kind==="co")continue;
      a=byId[e.a];b=byId[e.b];
      if(!a||!b)continue;
      var rest=e.kind==="spoke"?96:(e.kind==="supersede"?78:155);
      var kSpring=e.kind==="spoke"?0.009:0.004;
      dx=b.x-a.x;dy=b.y-a.y;
      d=Math.sqrt(dx*dx+dy*dy)||1;
      f=(d-rest)*kSpring;
      dx=dx/d*f;dy=dy/d*f;
      if(!a.fixed){a.vx+=dx;a.vy+=dy;}
      if(!b.fixed){b.vx-=dx;b.vy-=dy;}
    }
    for(i=0;i<ns.length;i++){
      var n=ns[i];
      if(n.fixed)continue;
      var pull=n.type==="hub"?0.0085:0.0022;
      n.vx+=(0-n.x)*pull*0.64;
      n.vy+=(0-n.y)*pull*1.06;
      if(n.state!=="active"&&n.type==="fact"){
        d=Math.sqrt(n.x*n.x+n.y*n.y)||1;
        n.vx+=n.x/d*0.045;
        n.vy+=n.y/d*0.036;
      }
      if(orbitOn&&!reduce&&n.type==="fact"&&n.hub){
        var h=byId[n.hub];
        if(h){
          var ox=n.x-h.x,oy=n.y-h.y,od=Math.sqrt(ox*ox+oy*oy)||1;
          var sgn=n.seed||(n.seed=((i%2===0)?1:-1));
          n.vx+=-oy/od*0.012*sgn;
          n.vy+=ox/od*0.012*sgn;
        }
      }
      n.vx*=0.84;n.vy*=0.84;
      var sp=Math.sqrt(n.vx*n.vx+n.vy*n.vy);
      if(sp>4){n.vx*=4/sp;n.vy*=4/sp;}
      n.x+=n.vx;n.y+=n.vy;
    }
  }

  function fitView(){
    var vis=G.nodes.filter(visible);
    if(!vis.length){view.x=0;view.y=0;view.k=1;updateZoomLabel();draw();return;}
    var minX=1e9,maxX=-1e9,minY=1e9,maxY=-1e9;
    vis.forEach(function(n){
      if(n.x<minX)minX=n.x;
      if(n.x>maxX)maxX=n.x;
      if(n.y<minY)minY=n.y;
      if(n.y>maxY)maxY=n.y;
    });
    var spanX=Math.max(180,maxX-minX+120);
    var spanY=Math.max(150,maxY-minY+110);
    var availW=Math.max(260,(sel&&W>720)?(W-340):(W-52));
    var availH=Math.max(200,H-96);
    var k=Math.min(availW/spanX,availH/spanY);
    view.k=Math.max(0.64,Math.min(1.45,k));
    view.x=(minX+maxX)/2;
    view.y=(minY+maxY)/2;
    updateZoomLabel();
    draw();
  }

  function adjacent(a,b){
    if(!a||!b)return false;
    if(a.hub===b.id||b.hub===a.id||a.id===b.superseded_by||b.id===a.superseded_by)return true;
    for(var i=0;i<G.edges.length;i++){
      var e=G.edges[i];
      if((e.a===a.id&&e.b===b.id)||(e.b===a.id&&e.a===b.id))return true;
    }
    return false;
  }

  function drawPill(x,y,w,h,r){
    var rr=Math.max(0,Math.min(r,w*0.5,h*0.5));
    ctx.beginPath();
    ctx.moveTo(x+rr,y);
    ctx.lineTo(x+w-rr,y);
    ctx.quadraticCurveTo(x+w,y,x+w,y+rr);
    ctx.lineTo(x+w,y+h-rr);
    ctx.quadraticCurveTo(x+w,y+h,x+w-rr,y+h);
    ctx.lineTo(x+rr,y+h);
    ctx.quadraticCurveTo(x,y+h,x,y+h-rr);
    ctx.lineTo(x,y+rr);
    ctx.quadraticCurveTo(x,y,x+rr,y);
    ctx.closePath();
  }

  /* ---------- Canvas Render ---------- */
  function drawBackdrop(){
    var dark=curTheme==="dark";
    ctx.setTransform(DPR,0,0,DPR,0,0);
    ctx.globalAlpha=1;
    ctx.clearRect(0,0,W,H);
    ctx.fillStyle=dark?"#0d121b":"#f4f8fd";
    ctx.fillRect(0,0,W,H);

    var cx=centerOffsetX(),cy=centerOffsetY();
    var grad=ctx.createRadialGradient(cx,cy,12,cx,cy,Math.max(W,H)*0.58);
    if(dark){
      grad.addColorStop(0,"rgba(92,138,255,0.11)");
      grad.addColorStop(0.45,"rgba(56,189,248,0.04)");
      grad.addColorStop(1,"rgba(13,18,27,0)");
    }else{
      grad.addColorStop(0,"rgba(59,108,246,0.07)");
      grad.addColorStop(0.5,"rgba(2,132,199,0.025)");
      grad.addColorStop(1,"rgba(244,248,253,0)");
    }
    ctx.fillStyle=grad;
    ctx.fillRect(0,0,W,H);

    if(dark){
      for(var i=0;i<BG_STARS.length;i++){
        var st=BG_STARS[i];
        ctx.fillStyle="rgba(205,224,255,"+st.a.toFixed(2)+")";
        ctx.beginPath();
        ctx.arc(st.u*W,st.v*H,st.r,0,6.28318);
        ctx.fill();
      }
    }else{
      ctx.fillStyle="rgba(15,35,75,0.055)";
      var step=28;
      for(var gx=18;gx<W;gx+=step){
        for(var gy=18;gy<H;gy+=step){
          ctx.fillRect(gx,gy,1.2,1.2);
        }
      }
    }

    if(G.nodes.length>0){
      var o=w2s({x:0,y:0});
      ctx.save();
      ctx.strokeStyle=dark?"rgba(186,214,255,0.05)":"rgba(59,108,246,0.065)";
      ctx.lineWidth=1;
      ctx.setLineDash([4,6]);
      [135,245,365].forEach(function(rad){
        ctx.beginPath();
        ctx.arc(o.x,o.y,rad*view.k,0,6.28318);
        ctx.stroke();
      });
      ctx.restore();
    }
  }

  function draw(){
    if(!W||!H)return;
    drawBackdrop();
    if(!G.nodes.length)return;

    var dark=curTheme==="dark";
    var hasQ=searchQ.length>0;
    var i,e,a,b,p1,p2;

    /* 1. Edges */
    for(i=0;i<G.edges.length;i++){
      e=G.edges[i];
      a=byId[e.a];b=byId[e.b];
      if(!a||!b||!visible(a)||!visible(b))continue;
      var lit=(hover&&(hover.id===e.a||hover.id===e.b))||(sel&&(sel.id===e.a||sel.id===e.b));
      if(e.kind==="co"&&!lit)continue;
      var qDim=hasQ&&!(matchesSearch(a,searchQ)||matchesSearch(b,searchQ));
      p1=w2s(a);p2=w2s(b);

      ctx.save();
      ctx.lineWidth=lit?1.65:1.1;
      if(qDim)ctx.globalAlpha=0.18;

      if(e.kind==="spoke"){
        ctx.strokeStyle=lit
          ?(dark?"rgba(117,157,255,0.78)":"rgba(37,84,232,0.70)")
          :(dark?"rgba(92,138,255,0.22)":"rgba(59,108,246,0.20)");
      }else if(e.kind==="supersede"){
        ctx.strokeStyle=lit
          ?(dark?"rgba(251,191,36,0.85)":"rgba(180,83,9,0.78)")
          :(dark?"rgba(251,191,36,0.42)":"rgba(180,83,9,0.40)");
        ctx.setLineDash([5,4]);
      }else if(e.kind==="assoc"){
        ctx.strokeStyle=lit
          ?(dark?"rgba(167,155,255,0.80)":"rgba(109,94,252,0.72)")
          :(dark?"rgba(148,136,255,0.24)":"rgba(109,94,252,0.22)");
        if(e.rel==="cooccur"||e.rel==="coattr")ctx.setLineDash([3,4]);
      }else{
        ctx.strokeStyle=dark?"rgba(56,189,248,0.42)":"rgba(2,132,199,0.36)";
        ctx.setLineDash([2,4]);
      }
      ctx.beginPath();
      ctx.moveTo(p1.x,p1.y);
      ctx.lineTo(p2.x,p2.y);
      ctx.stroke();
      ctx.setLineDash([]);

      if(e.kind==="supersede"){
        var mx=p1.x+(p2.x-p1.x)*0.70,my=p1.y+(p2.y-p1.y)*0.70;
        var ang=Math.atan2(p2.y-p1.y,p2.x-p1.x);
        ctx.fillStyle=dark?"rgba(251,191,36,0.85)":"rgba(180,83,9,0.80)";
        ctx.beginPath();
        ctx.moveTo(mx+Math.cos(ang)*5.5,my+Math.sin(ang)*5.5);
        ctx.lineTo(mx+Math.cos(ang+2.5)*4.5,my+Math.sin(ang+2.5)*4.5);
        ctx.lineTo(mx+Math.cos(ang-2.5)*4.5,my+Math.sin(ang-2.5)*4.5);
        ctx.closePath();
        ctx.fill();
      }
      ctx.restore();
    }

    /* 2. Nodes */
    var labelQueue=[];
    for(i=0;i<G.nodes.length;i++){
      var n=G.nodes[i];
      if(!visible(n))continue;
      var p=w2s(n);
      var r=Math.max(3,radiusOf(n)*Math.pow(view.k,0.65));
      var pal=nodePalette(n);
      var isHot=(hover&&hover.id===n.id)||(sel&&sel.id===n.id);
      var isQMatch=hasQ&&matchesSearch(n,searchQ);
      var hoverDim=hover&&!isHot&&!adjacent(hover,n);
      var selDim=!hover&&sel&&!isHot&&!adjacent(sel,n);
      var alpha=1;
      if(hasQ&&!isQMatch)alpha=0.20;
      else if(hoverDim)alpha=0.45;
      else if(selDim)alpha=0.82;
      else if(n.state!=="active")alpha=0.68;

      ctx.save();
      ctx.globalAlpha=alpha;

      /* Pinned Amber Halo Ring */
      if(n.type==="fact"&&n.state==="active"&&n.pinned){
        ctx.beginPath();
        ctx.arc(p.x,p.y,r+5,0,6.28318);
        ctx.fillStyle=dark?"rgba(251,191,36,0.14)":"rgba(217,119,6,0.12)";
        ctx.fill();
        ctx.strokeStyle=dark?"#fbbf24":"#d97706";
        ctx.lineWidth=1.8;
        ctx.stroke();
      }

      /* Search Match Highlight Ring */
      if(isQMatch){
        ctx.beginPath();
        ctx.arc(p.x,p.y,r+7.5,0,6.28318);
        ctx.strokeStyle=dark?"#38bdf8":"#2554e8";
        ctx.lineWidth=2;
        ctx.stroke();
      }

      /* Selected / Hovered Reticle */
      if(isHot){
        ctx.beginPath();
        ctx.arc(p.x,p.y,r+6.5,0,6.28318);
        ctx.strokeStyle=dark?"#eef4ff":"#121b2b";
        ctx.lineWidth=1.7;
        ctx.stroke();
      }

      if(n.type==="hub"){
        ctx.beginPath();
        ctx.arc(p.x,p.y,r+5.2,0,6.28318);
        ctx.fillStyle=pal.glow;
        ctx.fill();
        ctx.strokeStyle=pal.ring;
        ctx.lineWidth=1.5;
        ctx.stroke();

        ctx.fillStyle=pal.fill;
        ctx.beginPath();
        ctx.arc(p.x,p.y,r,0,6.28318);
        ctx.fill();

        ctx.fillStyle=pal.core;
        ctx.beginPath();
        ctx.arc(p.x,p.y,Math.max(2.2,r*0.34),0,6.28318);
        ctx.fill();
      }else if(n.state!=="active"){
        ctx.fillStyle=pal.fill;
        ctx.strokeStyle=pal.stroke;
        ctx.lineWidth=1.5;
        if(n.state==="tombstoned")ctx.setLineDash([2.5,2.5]);
        ctx.beginPath();
        ctx.arc(p.x,p.y,r,0,6.28318);
        ctx.fill();
        ctx.stroke();
        ctx.setLineDash([]);
      }else{
        ctx.beginPath();
        ctx.arc(p.x,p.y,r+(isHot?5.5:3.4),0,6.28318);
        ctx.fillStyle=pal.glow;
        ctx.fill();

        ctx.fillStyle=pal.fill;
        ctx.beginPath();
        ctx.arc(p.x,p.y,r,0,6.28318);
        ctx.fill();

        if(n.kind==="hard"){
          if(pal.ring){
            ctx.strokeStyle=pal.ring;
            ctx.lineWidth=1.6;
            ctx.stroke();
          }
          ctx.fillStyle=pal.core;
          ctx.beginPath();
          ctx.arc(p.x,p.y,Math.max(1.8,r*0.36),0,6.28318);
          ctx.fill();
        }
      }
      ctx.restore();

      if(n.type==="hub"||isHot||isQMatch||view.k>=0.72||n.kind==="hard"||n.pinned){
        var prio=isHot?100:(isQMatch?90:(n.type==="hub"?75:(n.pinned?65:(n.kind==="hard"?55:(n.state==="active"?35:15)))));
        labelQueue.push({n:n,p:p,r:r,alpha:alpha,hot:isHot||isQMatch,force:isHot,prio:prio+(n.score||0)});
      }
    }

    /* 3. Crisp Labels with Subtle Halo Pill & Screen-Space Collision Guard */
    labelQueue.sort(function(a,b){return b.prio-a.prio;});
    var placedBoxes=[];
    function boxHits(x1,y1,x2,y2){
      for(var bi=0;bi<placedBoxes.length;bi++){
        var bx=placedBoxes[bi];
        if(!(x2<bx.x1||x1>bx.x2||y2<bx.y1||y1>bx.y2))return true;
      }
      return false;
    }

    ctx.save();
    ctx.textBaseline="middle";
    ctx.textAlign="center";
    for(i=0;i<labelQueue.length;i++){
      var item=labelQueue[i],nd=item.n;
      var txt=(nd.type==="hub"?nd.disp:nd.text)||nd.text||"";
      var maxLen=item.hot?24:15;
      if(txt.length>maxLen)txt=txt.slice(0,maxLen-1)+"…";
      var isHub=nd.type==="hub";
      ctx.font=(isHub?"600 11.5px ":"500 11px ")+"system-ui,'Segoe UI','Microsoft YaHei UI',sans-serif";
      var tw=ctx.measureText(txt).width;
      var pw=tw+12,ph=isHub?20:18;
      var px=item.p.x-pw/2;
      var pyTop=item.p.y-item.r-ph-6;
      var pyBot=item.p.y+item.r+6;
      var py=pyTop;
      if(!item.force){
        if(boxHits(px-2,pyTop-2,px+pw+2,pyTop+ph+2)){
          if(!boxHits(px-2,pyBot-2,px+pw+2,pyBot+ph+2)){
            py=pyBot;
          }else{
            continue;
          }
        }
      }
      placedBoxes.push({x1:px-2,y1:py-2,x2:px+pw+2,y2:py+ph+2});

      ctx.globalAlpha=Math.min(1,item.alpha*(item.hot?1:0.94));
      drawPill(px,py,pw,ph,999);
      ctx.fillStyle=dark?"rgba(19,26,38,0.88)":"rgba(255,255,255,0.90)";
      ctx.fill();
      ctx.strokeStyle=item.hot
        ?(dark?"rgba(117,157,255,0.55)":"rgba(37,84,232,0.40)")
        :(dark?"rgba(186,214,255,0.12)":"rgba(15,35,75,0.09)");
      ctx.lineWidth=1;
      ctx.stroke();

      if(nd.state!=="active"){
        ctx.fillStyle=dark?"#94a6c2":"#52627a";
      }else if(isHub){
        ctx.fillStyle=dark?"#c7dbff":"#1e46c7";
      }else{
        ctx.fillStyle=dark?"#eef4ff":"#121b2b";
      }
      ctx.fillText(txt,item.p.x,py+ph/2+0.5);
    }
    ctx.restore();
  }

  var simBudget=0,rafPending=false;
  function wakeSim(frames){
    if(reduce)return;
    simBudget=Math.max(simBudget,frames||65);
    if(!rafPending&&curMode==="graph"){
      rafPending=true;
      requestAnimationFrame(loop);
    }
  }
  function loop(){
    rafPending=false;
    if(curMode!=="graph"||!G.nodes.length||document.hidden)return;
    if(drag||simBudget>0){
      if(simBudget>0)simBudget--;
      physicsStep(false);
      draw();
      rafPending=true;
      requestAnimationFrame(loop);
    }
  }

  /* ---------- Hit Testing & Node Inspector (#panel) ---------- */
  function canvasPoint(e){
    var rect=cv.getBoundingClientRect();
    return{x:e.clientX-rect.left,y:e.clientY-rect.top};
  }
  function hitScreen(sp){
    var best=null,bestD2=1e9;
    for(var i=0;i<G.nodes.length;i++){
      var n=G.nodes[i];
      if(!visible(n))continue;
      var s=w2s(n);
      var hr=Math.max(12,radiusOf(n)*Math.pow(view.k,0.65)+7);
      var dx=sp.x-s.x,dy=sp.y-s.y,d2=dx*dx+dy*dy;
      if(d2<=hr*hr&&d2<bestD2){bestD2=d2;best=n;}
    }
    return best;
  }

  function showTip(n,clientPt){
    var t=document.getElementById("tip");
    if(sel&&sel.id===n.id){t.style.display="none";return;}
    var meta="";
    if(n.type==="fact"){
      meta=(KIND_CN[n.kind]||n.kind)+" · 保持度 "+Math.round((n.score||0)*100)+"%";
      if(n.pinned)meta+=" · 已钉住";
      if(n.state!=="active")meta+=" · "+(n.state==="superseded"?"已被新说法替代":"已作废");
    }else{
      var cnt=G.nodes.filter(function(x){return x.type==="fact"&&x.hub===n.id&&x.state==="active";}).length;
      meta="主题枢纽 · 关联现行记忆 "+cnt+" 条";
    }
    var titleStr=(n.type==="hub"?n.disp:n.text)||n.text||"";
    t.innerHTML="<b>"+esc(titleStr)+"</b><span>"+esc(meta)+"</span>";
    t.style.display="block";
    t.style.left=Math.min(innerWidth-305,clientPt.x+14)+"px";
    t.style.top=Math.min(innerHeight-95,clientPt.y+14)+"px";
  }

  function closePanel(){
    sel=null;
    panelEditFid="";
    var p=document.getElementById("panel");
    p.classList.remove("open");
    document.getElementById("zoomBar").classList.remove("shifted");
    draw();
  }

  function kindBadgeHtml(kind){
    var cls="bdg-"+(kind||"general");
    return'<span class="bdg '+cls+'">'+esc(KIND_CN[kind]||kind)+"</span>";
  }

  function showPanel(n){
    if(panelEditFid&&panelEditFid!==n.id)panelEditFid="";
    sel=n;
    document.getElementById("tip").style.display="none";
    var p=document.getElementById("panel");
    p.classList.add("open");
    document.getElementById("zoomBar").classList.add("shifted");

    var badges=kindBadgeHtml(n.type==="hub"?"hub":n.kind);
    if(n.type==="fact"){
      if(n.pinned&&n.state==="active")badges+='<span class="bdg bdg-pin">已钉住</span>';
      if(n.state==="active")badges+='<span class="bdg bdg-ok">活跃</span>';
      else if(n.state==="superseded")badges+='<span class="bdg bdg-dead">已被顶替</span>';
      else badges+='<span class="bdg bdg-dead">已作废</span>';
    }

    var isEditing=(n.type==="fact"&&panelEditFid===n.id);
    var headEditBtn=n.type==="fact"
      ?('<button type="button" class="p-edit-trig'+(isEditing?" on":"")+'" id="pEditBtn" title="原地修改记忆文本">'
        +'<svg class="ic" viewBox="0 0 24 24" style="width:12.5px;height:12.5px" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>'
        +'<span>改字</span></button>')
      :"";

    var topExtraHtml="";
    var bodyHtml="";
    if(n.type==="fact"){
      topExtraHtml+='<div class="p-edit-bar'+(isEditing?" open":"")+'" id="pEditBar">'
        +'<input type="text" class="p-edit-inp" id="pEditInput" value="'+esc(n.text)+'" maxlength="240" autocomplete="off" aria-label="修改记忆文本">'
        +'<button type="button" class="op-btn op-save" id="pEditSave">保存</button>'
        +'<button type="button" class="op-btn" id="pEditCancel">取消</button>'
        +'</div>';
      if(n.quote){
        topExtraHtml+='<div class="p-quote" id="pQuote" title="'+esc(n.quote)+'">'
          +'<span class="pq-lbl">出处原话</span>'
          +'<span class="pq-txt">“'+esc(n.quote)+'”</span>'
          +'</div>';
      }

      var scPct=Math.max(0,Math.min(100,Math.round((n.score||0)*100)));
      var dsPct=Math.max(0,Math.min(100,Math.round((n.dscore!=null?n.dscore:1)*100)));
      bodyHtml+='<div class="meter-box">'
        +'<div class="meter-row"><div class="meter-lbl"><span>记忆保持度</span><b>'+scPct+'%</b></div>'
        +'<div class="meter-track"><div class="meter-fill'+(n.pinned?" m-pin":"")+'" style="width:'+scPct+'%"></div></div></div>'
        +'<div class="meter-row"><div class="meter-lbl"><span>细节鲜活度</span><b>'+dsPct+'%</b></div>'
        +'<div class="meter-track"><div class="meter-fill m-detail" style="width:'+dsPct+'%"></div></div></div>'
        +'</div>';

      var rows="";
      function addRow(k,vHtml){rows+='<div class="p-row"><span>'+esc(k)+'</span><span>'+vHtml+'</span></div>';}
      addRow("记忆编号",esc(n.id));
      addRow("所属主题",esc(humanTopic(n.hubLabel||n.topic||"杂记")));
      addRow("被想起次数",esc((n.mentions||0)+" 次"));
      addRow("首次记录",esc(fmtDate(n.first_ts)));
      addRow("最近激活",esc(fmtDate(n.last_ts)));
      addRow("写入来源",esc(SRC_CN[n.source]||n.source||"—"));

      if(n.superseded_by){
        var newer=byId[n.superseded_by];
        addRow("现役新条",newer
          ?'<button type="button" class="link-jump" data-jump="'+esc(newer.id)+'">'+esc(newer.text)+'</button>'
          :esc(n.superseded_by));
      }
      var olderList=supersededMap[n.id]||[];
      if(olderList.length){
        var firstOld=byId[olderList[0]];
        if(firstOld){
          addRow("替代旧条",'<button type="button" class="link-jump" data-jump="'+esc(firstOld.id)+'">'+esc(firstOld.text)+'</button>');
        }
      }
      bodyHtml+='<div class="p-rows">'+rows+'</div>';

      if(n.state==="active"){
        var pinAct=n.pinned?"unpin":"pin";
        var pinTxt=n.pinned?"取消钉住":"钉住免衰减";
        bodyHtml+='<div class="ops-group">'
          +'<div class="ops">'
          +'<button type="button" class="op-btn op-pin'+(n.pinned?" pinned":"")+'" data-a="'+pinAct+'">'+pinTxt+'</button>'
          +'<button type="button" class="op-btn op-danger" data-a="invalidate">作废</button>'
          +'</div>'
          +'<div class="ops-sub">档位切换</div>'
          +'<div class="ops">'
          +'<button type="button" class="op-btn'+(n.kind==="hard"?" on":"")+'" data-a="tier" data-k="hard">升硬事实</button>'
          +'<button type="button" class="op-btn'+(n.kind==="general"?" on":"")+'" data-a="tier" data-k="general">设为一般</button>'
          +'<button type="button" class="op-btn'+(n.kind==="note"?" on":"")+'" data-a="tier" data-k="note">设为笔记</button>'
          +'</div></div>';
      }else if(n.state==="tombstoned"){
        bodyHtml+='<div class="ops-group"><div class="ops">'
          +'<button type="button" class="op-btn op-ok" data-a="restore">恢复为活跃记忆</button>'
          +'</div></div>';
      }
    }else{
      var children=G.nodes.filter(function(f){return f.type==="fact"&&f.hub===n.id;});
      var actCnt=children.filter(function(f){return f.state==="active";}).length;
      bodyHtml+='<div class="p-rows">'
        +'<div class="p-row"><span>关联现行记忆</span><span>'+actCnt+' 条</span></div>'
        +'<div class="p-row"><span>历史累计条目</span><span>'+children.length+' 条</span></div>'
        +'</div>';
      if(children.length){
        bodyHtml+='<div class="ops-sub">下属记忆星点（点击切换检视）</div><div class="hub-list">';
        children.slice(0,12).forEach(function(c){
          bodyHtml+='<button type="button" class="hub-item" data-jump="'+esc(c.id)+'">'+esc(c.text)+'</button>';
        });
        bodyHtml+='</div>';
      }
    }

    var headTitle=(n.type==="hub"?n.disp:n.text)||n.text||"";
    p.innerHTML='<div class="p-head"><div class="p-badges">'+badges+'</div>'
      +'<div class="p-head-acts">'+headEditBtn
      +'<button type="button" class="p-close" id="px" title="关闭面板" aria-label="关闭">'
      +'<svg class="ic" viewBox="0 0 24 24" style="width:15px;height:15px"><path d="M6 6l12 12M18 6L6 18"/></svg>'
      +'</button></div></div>'
      +'<h3>'+esc(headTitle)+'</h3>'+topExtraHtml+bodyHtml;

    document.getElementById("px").onclick=closePanel;
    var pEditBtn=document.getElementById("pEditBtn");
    var pEditBar=document.getElementById("pEditBar");
    var pEditInput=document.getElementById("pEditInput");
    if(pEditBtn&&pEditBar&&pEditInput){
      var submitPanelEdit=function(){
        var val=pEditInput.value.trim();
        if(val.length<2){toast("记忆内容至少 2 个字符");pEditInput.focus();return;}
        panelEditFid="";
        if(val===n.text){
          pEditBar.classList.remove("open");
          pEditBtn.classList.remove("on");
          return;
        }
        postEdit({action:"edit",fid:n.id,text:val},n.id);
      };
      var cancelPanelEdit=function(){
        panelEditFid="";
        pEditInput.value=n.text;
        pEditBar.classList.remove("open");
        pEditBtn.classList.remove("on");
      };
      pEditBtn.onclick=function(){
        var openNow=!pEditBar.classList.contains("open");
        panelEditFid=openNow?n.id:"";
        pEditBar.classList.toggle("open",openNow);
        pEditBtn.classList.toggle("on",openNow);
        if(openNow){
          pEditInput.value=n.text;
          setTimeout(function(){
            pEditInput.focus();
            try{pEditInput.setSelectionRange(pEditInput.value.length,pEditInput.value.length);}catch(_e){}
          },15);
        }
      };
      document.getElementById("pEditSave").onclick=submitPanelEdit;
      document.getElementById("pEditCancel").onclick=cancelPanelEdit;
      pEditInput.addEventListener("keydown",function(ev){
        if(ev.key==="Enter"){ev.preventDefault();submitPanelEdit();}
        else if(ev.key==="Escape"){ev.preventDefault();ev.stopPropagation();cancelPanelEdit();}
      });
    }
    p.querySelectorAll("[data-jump]").forEach(function(btn){
      btn.onclick=function(){
        var target=byId[btn.getAttribute("data-jump")];
        if(target){
          view.x=target.x;view.y=target.y;
          showPanel(target);
          draw();
        }
      };
    });
    p.querySelectorAll(".ops button[data-a]").forEach(function(btn){
      btn.onclick=function(){
        var act=btn.getAttribute("data-a");
        var k=btn.getAttribute("data-k");
        if(act==="tier"&&k===n.kind)return;
        postEdit({action:act,fid:n.id,kind:k},n.id);
      };
    });
    draw();
  }

  /* ---------- Canvas Mouse & Wheel Events ---------- */
  cv.addEventListener("mousedown",function(e){
    if(e.button!==0)return;
    moved=0;
    var sp=canvasPoint(e);
    downPt={x:e.clientX,y:e.clientY};
    var n=hitScreen(sp);
    if(n){
      drag=n;
      n.fixed=true;
    }else{
      pan={x:e.clientX,y:e.clientY,vx:view.x,vy:view.y};
    }
    cv.classList.add("grabbing");
  });

  addEventListener("mousemove",function(e){
    if(downPt){
      moved=Math.hypot(e.clientX-downPt.x,e.clientY-downPt.y);
    }
    if(drag){
      var w=s2w(canvasPoint(e));
      drag.x=w.x;drag.y=w.y;drag.vx=0;drag.vy=0;
      wakeSim(50);
      draw();
      return;
    }
    if(pan){
      view.x=pan.vx-(e.clientX-pan.x)/view.k;
      view.y=pan.vy-(e.clientY-pan.y)/view.k;
      draw();
      return;
    }
    if(curMode!=="graph")return;
    var sp=canvasPoint(e);
    if(sp.x<0||sp.y<0||sp.x>W||sp.y>H){
      document.getElementById("tip").style.display="none";
      return;
    }
    var n=hitScreen(sp);
    if(hover!==n){hover=n;draw();}
    cv.style.cursor=n?"pointer":"grab";
    if(n)showTip(n,{x:e.clientX,y:e.clientY});
    else document.getElementById("tip").style.display="none";
  });

  addEventListener("mouseup",function(e){
    var wasClick=moved<5;
    if(drag){
      var clickedNode=drag;
      drag.fixed=false;
      drag=null;
      if(wasClick)showPanel(clickedNode);
      else wakeSim(55);
    }else if(pan){
      pan=null;
      if(wasClick){
        var n=hitScreen(canvasPoint(e));
        if(n)showPanel(n);
        else closePanel();
      }
    }
    downPt=null;
    cv.classList.remove("grabbing");
  });

  cv.addEventListener("wheel",function(e){
    e.preventDefault();
    var sp=canvasPoint(e);
    var before=s2w(sp);
    var nextK=view.k*(e.deltaY<0?1.13:0.885);
    nextK=Math.max(0.28,Math.min(3.8,nextK));
    view.k=nextK;
    view.x=before.x-(sp.x-centerOffsetX())/nextK;
    view.y=before.y-(sp.y-centerOffsetY())/nextK;
    updateZoomLabel();
    draw();
  },{passive:false});

  /* ---------- Zoom Toolbar ---------- */
  function zoomStep(mult){
    view.k=Math.max(0.28,Math.min(3.8,view.k*mult));
    updateZoomLabel();
    draw();
  }
  document.getElementById("zIn").onclick=function(){zoomStep(1.18);};
  document.getElementById("zOut").onclick=function(){zoomStep(0.84);};
  document.getElementById("zVal").onclick=function(){view.k=1;updateZoomLabel();draw();};
  document.getElementById("zFit").onclick=fitView;

  /* ---------- Filter Chips (Synced Across Graph & Ledger) ---------- */
  function buildFilterBars(){
    var gEl=document.getElementById("chips");
    var lEl=document.getElementById("ledgerChips");
    gEl.innerHTML="";
    lEl.innerHTML="";
    FILTERS.forEach(function(f){
      var b1=document.createElement("button");
      b1.type="button";
      b1.className="chip-btn"+(activeFilter===f.k?" on":"");
      b1.textContent=f.n;
      b1.onclick=function(){setFilter(f.k);};
      gEl.appendChild(b1);

      var b2=document.createElement("button");
      b2.type="button";
      b2.className="l-chip"+(activeFilter===f.k?" on":"");
      b2.textContent=f.n;
      b2.onclick=function(){setFilter(f.k);};
      lEl.appendChild(b2);
    });
  }
  function setFilter(k){
    activeFilter=k;
    buildFilterBars();
    renderLedger();
    draw();
  }
  buildFilterBars();

  /* ---------- Mode Switch ---------- */
  function setMode(m){
    curMode=(m==="ledger")?"ledger":"graph";
    var gBtn=document.getElementById("modeGraph");
    var lBtn=document.getElementById("modeLedger");
    var gPane=document.getElementById("graphView");
    var lPane=document.getElementById("ledgerView");
    gBtn.classList.toggle("on",curMode==="graph");
    lBtn.classList.toggle("on",curMode==="ledger");
    gBtn.setAttribute("aria-selected",curMode==="graph"?"true":"false");
    lBtn.setAttribute("aria-selected",curMode==="ledger"?"true":"false");
    gPane.classList.toggle("on",curMode==="graph");
    lPane.classList.toggle("on",curMode==="ledger");
    document.getElementById("tip").style.display="none";
    if(curMode==="graph"){
      resize();
    }else{
      renderLedger();
      renderOverview();
    }
  }
  document.getElementById("modeGraph").onclick=function(){setMode("graph");};
  document.getElementById("modeLedger").onclick=function(){setMode("ledger");};

  /* ---------- Search Input ---------- */
  var searchEl=document.getElementById("searchInput");
  var searchClearEl=document.getElementById("searchClear");
  if(searchQ){
    searchEl.value=searchQ;
    searchClearEl.classList.add("show");
  }
  searchEl.addEventListener("input",function(){
    searchQ=searchEl.value.trim();
    searchClearEl.classList.toggle("show",searchQ.length>0);
    renderLedger();
    draw();
  });
  searchClearEl.onclick=function(){
    searchEl.value="";
    searchQ="";
    searchClearEl.classList.remove("show");
    renderLedger();
    draw();
  };

  /* ---------- Quick Add Drawer ---------- */
  var addDrawer=document.getElementById("addDrawer");
  var addInput=document.getElementById("addInput");
  function toggleAdd(forceOpen){
    var next=forceOpen!==undefined?forceOpen:!addDrawer.classList.contains("open");
    addDrawer.classList.toggle("open",next);
    resize();
    if(next)setTimeout(function(){addInput.focus();},20);
  }
  document.getElementById("btnAdd").onclick=function(){toggleAdd();};
  document.getElementById("emptyAddBtn").onclick=function(){toggleAdd(true);};
  document.getElementById("addCancel").onclick=function(){toggleAdd(false);};
  if(PARAMS.add==="1")toggleAdd(true);

  document.querySelectorAll("#addKindSeg .kind-opt").forEach(function(btn){
    btn.onclick=function(){
      addKind=btn.getAttribute("data-k")||"general";
      document.querySelectorAll("#addKindSeg .kind-opt").forEach(function(x){
        x.classList.toggle("on",x===btn);
      });
    };
  });

  function submitAdd(){
    var txt=addInput.value.trim();
    if(!txt){toast("请输入要记录的记忆内容");addInput.focus();return;}
    fetch(apiUrl("api/edit"),{
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:"add",text:txt,kind:addKind})
    }).then(function(r){return r.json();}).then(function(res){
      if(res&&res.ok){
        addInput.value="";
        toast("已写入识海");
        refreshAll(res.fid||"");
      }else{
        var why=(res&&res.err)||"写入未通过";
        toast(why==="dup"?"识海中已存在相同现役记忆（已巩固提及）":"写入未成功："+why);
        refreshAll();
      }
    }).catch(function(){toast("网络请求失败");});
  }
  document.getElementById("addSubmit").onclick=submitAdd;
  addInput.addEventListener("keydown",function(e){
    if(e.key==="Enter")submitAdd();
    else if(e.key==="Escape")toggleAdd(false);
  });

  /* ---------- Theme Toggle & Refresh Buttons ---------- */
  document.getElementById("themeBtn").onclick=function(){
    setTheme(curTheme==="dark"?"light":"dark",true);
  };
  document.getElementById("rf").onclick=function(){
    var b=document.getElementById("rf");
    b.classList.remove("spinning");
    void b.offsetWidth;
    b.classList.add("spinning");
    refreshAll();
    toast("已同步识海最新状态");
  };

  /* ---------- Copy Prompt Card ---------- */
  document.getElementById("copyCardBtn").onclick=function(){
    var txt=OV.card||"";
    if(!txt){toast("当前注入卡为空");return;}
    if(navigator.clipboard&&navigator.clipboard.writeText){
      navigator.clipboard.writeText(txt).then(function(){toast("已复制对话注入卡");}).catch(function(){});
    }else{
      toast("当前环境不支持剪贴板写入");
    }
  };

  /* ---------- Ledger Sorting ---------- */
  document.querySelectorAll("#sortSeg .sort-btn").forEach(function(btn){
    btn.onclick=function(){
      sortBy=btn.getAttribute("data-sort")||"score";
      document.querySelectorAll("#sortSeg .sort-btn").forEach(function(x){
        x.classList.toggle("on",x===btn);
      });
      renderLedger();
    };
  });

  /* ---------- Edit & Shadow Actions ---------- */
  function postEdit(payload,keepSelId){
    fetch(apiUrl("api/edit"),{
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(payload)
    }).then(function(r){return r.json();}).then(function(res){
      if(res&&res.ok){
        var msgMap={
          edit:"已修订记忆文本（事件流可追溯）",
          pin:"已钉住免衰减",
          unpin:"已取消钉住",
          tier:"已更新记忆档位",
          invalidate:"已作废为墓碑（可随时恢复）",
          restore:"已恢复为活跃记忆",
          approve_shadow:"已完成影子记忆转正"
        };
        toast(msgMap[payload.action]||"操作已生效");
      }else if(res&&res.err){
        toast("操作未生效："+res.err);
      }
      refreshAll(keepSelId||(sel&&sel.id)||"");
    }).catch(function(){toast("请求失败");});
  }

  document.getElementById("approveAllBtn").onclick=function(){
    postEdit({action:"approve_shadow",idx:"all"});
  };

  /* ---------- Render Overview & Ledger ---------- */
  function renderOverview(){
    var doc=OV.doctor||{ok:true,issues:[]};
    var issues=doc.issues||[];
    var docBadge=document.getElementById("docBadge");
    var docText=document.getElementById("docText");
    if(doc.ok&&issues.length===0){
      docBadge.className="bdg bdg-ok";
      docText.textContent="事件流一致";
    }else{
      docBadge.className="bdg bdg-pin";
      docText.textContent=issues[0]||("待关注 "+issues.length+" 项");
    }
    var h=OV.health||{};
    document.getElementById("healthMeta").textContent=
      "事件 "+(h.events||0)+" · 现行 "+(h.active!=null?h.active:(G.stats.active||0));

    var cardStr=(OV.card||"").trim();
    var box=document.getElementById("cardBox");
    var clausesEl=document.getElementById("cardClauses");
    if(cardStr){
      box.textContent=cardStr;
      var parts=cardStr.split("；").filter(Boolean);
      clausesEl.innerHTML=parts.map(function(c){
        return'<span class="clause-chip">'+esc(c)+'</span>';
      }).join("");
    }else{
      box.textContent="（当前尚无达到注入门槛的活跃记忆，写入硬事实或新记忆后将在此实时预览）";
      clausesEl.innerHTML="";
    }

    var sh=OV.shadow||[];
    var shBadge=document.getElementById("shadowBadge");
    shBadge.textContent=String(sh.length);
    shBadge.classList.toggle("show",sh.length>0);

    var shCard=document.getElementById("shadowCard");
    shCard.classList.toggle("show",sh.length>0);
    document.getElementById("shadowCountPill").textContent=sh.length+" 条";
    var shList=document.getElementById("shadowList");
    if(sh.length){
      shList.innerHTML=sh.map(function(it){
        var vLabel=VERDICT_CN[it.verdict]||it.verdict||"候选";
        var simHtml=it.similar_text?('<span class="shadow-sim">相似现役：「'+esc(it.similar_text)+'」</span>'):"";
        return'<div class="shadow-row">'
          +'<div class="shadow-main">'
          +'<span class="bdg bdg-pin">'+esc(vLabel)+'</span>'
          +kindBadgeHtml(it.kind||"general")
          +'<span class="shadow-txt">'+esc(it.text)+'</span>'
          +simHtml
          +'</div>'
          +'<button type="button" class="btn btn-primary" data-sh-idx="'+it.idx+'">转正落库</button>'
          +'</div>';
      }).join("");
      shList.querySelectorAll("[data-sh-idx]").forEach(function(btn){
        btn.onclick=function(){
          postEdit({action:"approve_shadow",idx:parseInt(btn.getAttribute("data-sh-idx"),10)});
        };
      });
    }else{
      shList.innerHTML="";
    }
  }

  function renderLedger(){
    var facts=G.nodes.filter(function(n){
      return n.type==="fact"&&matchesFactFilter(n,activeFilter)&&matchesSearch(n,searchQ);
    });
    facts.sort(function(a,b){
      if(a.state==="active"&&b.state!=="active")return -1;
      if(a.state!=="active"&&b.state==="active")return 1;
      if(sortBy==="recent")return(b.last_ts||0)-(a.last_ts||0);
      if((b.pinned?1:0)!==(a.pinned?1:0))return(b.pinned?1:0)-(a.pinned?1:0);
      return(b.score||0)-(a.score||0);
    });

    document.getElementById("ledgerCount").textContent=facts.length+" 条";
    var listEl=document.getElementById("ledgerList");
    if(!facts.length){
      listEl.innerHTML='<div class="prompt-box" style="text-align:center;color:var(--muted)">当前筛选条件下暂无匹配记忆条目</div>';
      return;
    }

    listEl.innerHTML=facts.map(function(f){
      var isDead=f.state!=="active";
      var scPct=Math.max(0,Math.min(100,Math.round((f.score||0)*100)));
      var subLine="编号 "+esc(f.id)+" · 来源 "+esc(SRC_CN[f.source]||f.source||"—");
      if(f.quote&&f.quote!==f.text){
        subLine+=' · <span class="l-quote">出处：“'+esc(f.quote)+'”</span>';
      }
      if(f.state==="superseded"&&f.superseded_by){
        var nw=byId[f.superseded_by];
        subLine+=" · 已被「"+esc(nw?nw.text:f.superseded_by)+"」替代";
      }else if(f.state==="tombstoned"){
        subLine+=" · 已作废墓碑";
      }

      var rowEditHtml="";
      if(ledgerEditFid===f.id){
        rowEditHtml='<div class="l-edit-bar" data-edit-wrap="'+esc(f.id)+'">'
          +'<input type="text" class="p-edit-inp l-edit-inp" data-edit-inp="'+esc(f.id)+'" value="'+esc(f.text)+'" maxlength="240" autocomplete="off" aria-label="修改记忆文本">'
          +'<button type="button" class="op-btn op-save" data-edit-save="'+esc(f.id)+'">保存</button>'
          +'<button type="button" class="op-btn" data-edit-cancel="'+esc(f.id)+'">取消</button>'
          +'</div>';
      }

      var tags=kindBadgeHtml(f.kind);
      if(f.pinned&&!isDead)tags+='<span class="bdg bdg-pin">已钉住</span>';
      if(isDead)tags+='<span class="bdg bdg-dead">'+(f.state==="superseded"?"被顶替":"已作废")+'</span>';
      tags+='<span class="topic-tag">'+esc(humanTopic(f.hubLabel||f.topic||"杂记"))+'</span>';

      var ops="";
      if(f.state==="active"){
        ops+='<button type="button" class="op-btn'+(ledgerEditFid===f.id?" on":"")+'" data-edit-row="'+esc(f.id)+'">改字</button>';
        ops+='<button type="button" class="op-btn op-pin'+(f.pinned?" pinned":"")+'" data-fid="'+esc(f.id)+'" data-a="'+(f.pinned?"unpin":"pin")+'">'+(f.pinned?"取消钉住":"钉住")+'</button>';
        if(f.kind!=="hard"){
          ops+='<button type="button" class="op-btn" data-fid="'+esc(f.id)+'" data-a="tier" data-k="hard">升硬事实</button>';
        }else{
          ops+='<button type="button" class="op-btn" data-fid="'+esc(f.id)+'" data-a="tier" data-k="general">改一般</button>';
        }
        ops+='<button type="button" class="op-btn" data-locate="'+esc(f.id)+'">星图定位</button>';
        ops+='<button type="button" class="op-btn op-danger" data-fid="'+esc(f.id)+'" data-a="invalidate">作废</button>';
      }else if(f.state==="tombstoned"){
        ops+='<button type="button" class="op-btn'+(ledgerEditFid===f.id?" on":"")+'" data-edit-row="'+esc(f.id)+'">改字</button>';
        ops+='<button type="button" class="op-btn op-ok" data-fid="'+esc(f.id)+'" data-a="restore">恢复</button>';
        ops+='<button type="button" class="op-btn" data-locate="'+esc(f.id)+'">星图定位</button>';
      }else{
        ops+='<button type="button" class="op-btn" data-locate="'+esc(f.id)+'">星图定位</button>';
      }

      return'<div class="l-row'+(isDead?" is-dead":"")+'">'
        +'<div class="l-main"><div class="l-text">'+esc(f.text)+'</div><div class="l-sub l-meta">'+subLine+'</div>'+rowEditHtml+'</div>'
        +'<div class="l-tags">'+tags+'</div>'
        +'<div class="l-score"><div class="l-score-top"><span>保持度</span><b>'+scPct+'%</b></div>'
        +'<div class="meter-track"><div class="meter-fill'+(f.pinned?" m-pin":"")+'" style="width:'+scPct+'%"></div></div></div>'
        +'<div class="l-time">提及 '+(f.mentions||0)+' 次<br>最近 '+esc(fmtShort(f.last_ts))+'</div>'
        +'<div class="l-ops">'+ops+'</div>'
        +'</div>';
    }).join("");

    listEl.querySelectorAll("button[data-edit-row]").forEach(function(btn){
      btn.onclick=function(){
        var fid=btn.getAttribute("data-edit-row");
        ledgerEditFid=(ledgerEditFid===fid)?"":fid;
        renderLedger();
        if(ledgerEditFid){
          var inp=listEl.querySelector('[data-edit-inp="'+ledgerEditFid+'"]');
          if(inp){
            setTimeout(function(){
              inp.focus();
              try{inp.setSelectionRange(inp.value.length,inp.value.length);}catch(_e){}
            },15);
          }
        }
      };
    });
    listEl.querySelectorAll("button[data-edit-save]").forEach(function(btn){
      btn.onclick=function(){
        var fid=btn.getAttribute("data-edit-save");
        var inp=listEl.querySelector('[data-edit-inp="'+fid+'"]');
        if(!inp)return;
        var val=inp.value.trim();
        if(val.length<2){toast("记忆内容至少 2 个字符");inp.focus();return;}
        ledgerEditFid="";
        if(byId[fid]&&val===byId[fid].text){renderLedger();return;}
        postEdit({action:"edit",fid:fid,text:val});
      };
    });
    listEl.querySelectorAll("button[data-edit-cancel]").forEach(function(btn){
      btn.onclick=function(){
        ledgerEditFid="";
        renderLedger();
      };
    });
    listEl.querySelectorAll("input[data-edit-inp]").forEach(function(inp){
      inp.addEventListener("keydown",function(ev){
        var fid=inp.getAttribute("data-edit-inp");
        if(ev.key==="Enter"){
          ev.preventDefault();
          var val=inp.value.trim();
          if(val.length<2){toast("记忆内容至少 2 个字符");inp.focus();return;}
          ledgerEditFid="";
          if(byId[fid]&&val===byId[fid].text){renderLedger();return;}
          postEdit({action:"edit",fid:fid,text:val});
        }else if(ev.key==="Escape"){
          ev.preventDefault();
          ev.stopPropagation();
          ledgerEditFid="";
          renderLedger();
        }
      });
    });

    listEl.querySelectorAll("button[data-a]").forEach(function(btn){
      btn.onclick=function(){
        postEdit({
          action:btn.getAttribute("data-a"),
          fid:btn.getAttribute("data-fid"),
          kind:btn.getAttribute("data-k")
        });
      };
    });
    listEl.querySelectorAll("button[data-locate]").forEach(function(btn){
      btn.onclick=function(){
        var target=byId[btn.getAttribute("data-locate")];
        if(!target)return;
        if(!visible(target))setFilter("all");
        setMode("graph");
        view.x=target.x||0;
        view.y=target.y||0;
        view.k=Math.max(view.k,1.08);
        updateZoomLabel();
        showPanel(target);
      };
    });
  }

  /* ---------- Data Fetching ---------- */
  function fetchNamespaces(){
    var selEl=document.getElementById("nsSelect");
    if(!selEl)return Promise.resolve();
    return fetch("v1/namespaces").then(function(r){return r.json();}).then(function(d){
      var list=(d&&Array.isArray(d.namespaces))?d.namespaces:[];
      if(curNs&&list.indexOf(curNs)<0)list.push(curNs);
      if(list.length<=1){selEl.style.display="none";return;}
      selEl.innerHTML="";
      list.forEach(function(ns){
        var opt=document.createElement("option");
        opt.value=ns;opt.textContent="NS: "+ns;
        if((curNs||list[0])===ns)opt.selected=true;
        selEl.appendChild(opt);
      });
      selEl.style.display="inline-block";
    }).catch(function(){});
  }
  var nsSelEl=document.getElementById("nsSelect");
  if(nsSelEl){
    nsSelEl.addEventListener("change",function(){
      curNs=nsSelEl.value||"";
      initialSettled=false;
      closePanel();
      refreshAll();
    });
  }

  function fetchOverview(){
    return fetch(apiUrl("api/overview")).then(function(r){return r.json();}).then(function(d){
      if(d&&typeof d==="object"){
        OV=d;
        renderOverview();
      }
    }).catch(function(){});
  }

  function fetchGraph(focusFid){
    return fetch(apiUrl("api/graph")).then(function(r){return r.json();}).then(function(g){
      var old=byId,nu=[];
      G.edges=g.edges||[];
      G.stats=g.stats||{active:0,dead:0,pinned:0,by_kind:{}};
      supersededMap={};

      (g.nodes||[]).forEach(function(d){
        var n=old[d.id]||{};
        n.id=d.id;n.type=d.type;n.text=d.text;n.kind=d.kind;n.state=d.state;
        n.disp=d.type==="hub"?humanTopic(d.text):d.text;
        n.score=d.score;n.dscore=d.dscore;n.first_ts=d.first_ts;n.last_ts=d.last_ts;
        n.source=d.source;n.mentions=d.mentions;n.superseded_by=d.superseded_by||"";
        n.pinned=!!d.pinned;n.topic=d.topic||"";n.quote=d.quote||"";
        if(n.superseded_by){
          (supersededMap[n.superseded_by]=supersededMap[n.superseded_by]||[]).push(n.id);
        }
        nu.push(n);
      });
      G.nodes=nu;
      byId={};
      G.nodes.forEach(function(n){byId[n.id]=n;});

      G.edges.forEach(function(e){
        if(e.kind!=="spoke")return;
        var a=byId[e.a],b=byId[e.b];
        if(a&&a.type==="fact"&&b){a.hub=b.id;a.hubLabel=humanTopic(b.text);}
        if(b&&b.type==="fact"&&a){b.hub=a.id;b.hubLabel=humanTopic(a.text);}
      });

      seedPositions();
      if(!initialSettled&&G.nodes.length>0){
        for(var step=0;step<160;step++)physicsStep(false);
        initialSettled=true;
        if(autoSelParam){
          var pick=byId[autoSelParam]||G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active";}).sort(function(a,b){return(b.score||0)-(a.score||0);})[0];
          autoSelParam="";
          if(pick){
            if(autoEditParam&&pick.type==="fact"){panelEditFid=pick.id;autoEditParam=false;}
            showPanel(pick);
          }
        }
        fitView();
      }else if(focusFid&&byId[focusFid]){
        showPanel(byId[focusFid]);
      }else if(sel&&byId[sel.id]){
        showPanel(byId[sel.id]);
      }else if(sel&&!byId[sel.id]){
        closePanel();
      }

      var actHard=G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active"&&x.kind==="hard";}).length;
      var actPin=G.stats.pinned!=null?G.stats.pinned:G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active"&&x.pinned;}).length;
      document.getElementById("stAct").textContent=String(G.stats.active||0);
      document.getElementById("stHard").textContent=String(actHard);
      document.getElementById("stPin").textContent=String(actPin);
      document.getElementById("stDead").textContent=String(G.stats.dead||0);

      document.getElementById("graphEmpty").classList.toggle("show",G.nodes.length===0);
      renderLedger();
      draw();
    }).catch(function(){});
  }

  function setNamespace(ns){
    curNs=String(ns||"").trim();
    initialSettled=false;
    closePanel();
    refreshAll();
  }

  function refreshAll(focusFid){
    fetchNamespaces();
    fetchGraph(focusFid);
    fetchOverview();
  }

  /* ---------- Cross-Window postMessage Sync (shihai-* & legacy aurin-*) ---------- */
  window.addEventListener("message",function(ev){
    var msg=ev&&ev.data;
    if(!msg||typeof msg!=="object")return;
    var tp=msg.type||"";
    if((tp==="shihai-theme"||tp==="aurin-theme")&&(msg.theme==="light"||msg.theme==="dark")){
      setTheme(msg.theme,false);
    }else if(tp==="shihai-mem-refresh"||tp==="aurin-mem-refresh"){
      refreshAll();
    }else if((tp==="shihai-mem-mode"||tp==="aurin-mem-mode")&&(msg.mode==="graph"||msg.mode==="ledger")){
      setMode(msg.mode);
    }else if(tp==="shihai-mem-select"||tp==="aurin-mem-select"){
      var target=msg.fid?byId[msg.fid]:G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active";})[0];
      if(target){showPanel(target);fitView();}
    }else if(tp==="shihai-namespace"){
      setNamespace(msg.namespace||msg.ns||"");
    }
  });

  window.__MEMVIEW={
    setTheme:function(t){setTheme(t,false);},
    setMode:setMode,
    setNamespace:setNamespace,
    selectNode:function(fid){
      var n=fid?byId[fid]:G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active";})[0];
      if(n){showPanel(n);fitView();return true;}
      return false;
    },
    openEdit:function(fid){
      var n=fid?byId[fid]:(sel&&sel.type==="fact"?sel:G.nodes.filter(function(x){return x.type==="fact"&&x.state==="active";})[0]);
      if(n&&n.type==="fact"){panelEditFid=n.id;showPanel(n);fitView();return true;}
      return false;
    },
    openAdd:function(on){toggleAdd(on!==false);},
    fitView:fitView,
    refresh:refreshAll
  };

  /* ---------- Boot ---------- */
  setMode(curMode);
  resize();
  refreshAll();
  setInterval(refreshAll,60000);
})();
</script>
</body></html>
"""


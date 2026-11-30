"""Optional Chromium check of compiled CSS. Run after npm run build.
Requires Python playwright and a Chromium executable. No live API calls.
"""
import os
import re
from pathlib import Path
from playwright.sync_api import sync_playwright

css=next((Path(__file__).resolve().parents[2]/'dist/assets').glob('index-*.css')).read_text()
html='''<div style="padding:20px;background:white">
<div id="warning" class="status-warning-readable border p-3 text-sm">Auto execution paused pending verification.</div>
<div id="progress" class="status-progress-readable border p-3 text-xs">Running AI Debate: JUDGE EVALUATING (25s total)</div>
<p id="quant" class="text-amber-800 text-xs">Market data validation warning</p>
<div id="ready" class="readiness-readable bg-white text-xs">Historical Candle Readiness</div>
<button id="button" class="debate-run-button bg-gradient-to-r from-purple-600 to-indigo-600 text-white" disabled>Agents Deliberating...</button>
<p id="slate" class="text-slate-600">Readiness data</p>
<div id="cyan" class="bg-cyan-50 text-cyan-900">MCX status</div>
<div id="rose" class="bg-rose-950 text-rose-200">Error</div></div>'''

def lum(c):
    rgb=[int(n)/255 for n in re.findall(r'\d+',c)[:3]]
    return sum((v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4)*w for v,w in zip(rgb,[.2126,.7152,.0722]))

with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),headless=True,args=['--no-sandbox'])
    for width in (1280,390):
        page=browser.new_page(viewport={'width':width,'height':720})
        page.set_content('<style>'+css+'</style>'+html)
        pairs=page.evaluate('''() => [...document.querySelectorAll('[id]')].map(e=>{const s=getComputedStyle(e); let el=e; let bg=s.backgroundColor;while(bg==='rgba(0, 0, 0, 0)' && el.parentElement){el=el.parentElement;bg=getComputedStyle(el).backgroundColor}return {id:e.id,fg:s.color,bg,opacity:s.opacity,backgroundImage:s.backgroundImage};})''')
        for pair in pairs:
            a,b=sorted([lum(pair['fg']),lum(pair['bg'])]); ratio=(b+.05)/(a+.05)
            print(width,pair['id'],round(ratio,2),'opacity',pair['opacity'])
            assert ratio>=4.5 and pair['opacity']=='1' and pair['backgroundImage']=='none',pair
        page.close()
    browser.close()

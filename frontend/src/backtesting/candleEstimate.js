// Isolated historical OHLC estimate; no executable quote inference.
const MINUTE=60000, IST=19800000;
const date=t=>t.slice(0,10),time=t=>t.slice(11,16);
const round=n=>Math.round((n+Number.EPSILON)*100)/100;
const positive=n=>typeof n==='number'&&Number.isFinite(n)&&n>0;
const iso=n=>new Date(n+IST).toISOString().slice(0,19)+'+05:30';
const check=(ok,msg)=>{if(!ok)throw new Error(msg);};
export function parseMinuteBars(rows,label,expiry,real,isSession,parseTime,canonicalTime){
  let previous=-Infinity;
  return rows.map((r,i)=>{
    const name=label+'.minute_bars['+i+']';
    check(Array.isArray(r)&&r.length===6,name+': expected [timestamp,open,high,low,close,volume]');
    const [stamp,o,h,l,c,v]=r,ts=parseTime(stamp,name),t=canonicalTime(ts);
    check(ts>previous,name+': nonchronological/duplicate minute');previous=ts;
    check(ts%MINUTE===0&&time(t)>='09:16'&&time(t)<='15:30',name+': expected completed minute CLOSE during session');
    check(!real||isSession(date(t)),name+': outside target session');
    check(date(t)<=expiry,name+': minute after exact contract expiry');
    check([o,h,l,c].every(positive)&&h>=Math.max(o,c)&&l<=Math.min(o,c)&&h>=l,name+': invalid minute OHLC');
    check(Number.isSafeInteger(v)&&v>=0,name+': volume must be nonnegative integer contracts quantity');
    return [t,o,h,l,c,v];
  });
}
export function candleEvidence(dataset,dates){
  const days=new Set(dates);let minute_observations=0,positive_volume_minute_count=0,usable_volume_minute_count=0,minute_internal_gap_count=0,contract_sessions=0,zero_volume_minute_count=0,sublot_volume_minute_count=0;
  for(const c of dataset.contracts){
    // Expected calendar only for contract-days actually represented by an
    // imported observation, even if all minute rows are missing that day.
    const represented=new Set();
    for(const r of c.bars??[]){const d=date(r.timestamp);if(days.has(d))represented.add(d);}
    let prev=null,prevDay=null;
    for(const r of c.minute_bars??[]){
      const d=date(r[0]);if(!days.has(d))continue;
      represented.add(d);minute_observations++;
      if(r[5]===0)zero_volume_minute_count++;
      else {positive_volume_minute_count++;if(r[5]>=c.lot_size)usable_volume_minute_count++;else sublot_volume_minute_count++;}
      if(prev&&prevDay===d)minute_internal_gap_count+=Math.max(0,(Date.parse(r[0])-Date.parse(prev))/MINUTE-1);
      prev=r[0];prevDay=d;
    }
    contract_sessions+=represented.size;
  }
  const expected_minute_observations=375*contract_sessions,missing_minute_observations=expected_minute_observations-minute_observations;
  return {evaluation_mode:'CANDLE_ESTIMATED',contract_sessions,expected_minute_observations,minute_observations,missing_minute_observations,minute_coverage_pct:expected_minute_observations?minute_observations/expected_minute_observations:0,positive_volume_minute_count,usable_volume_minute_count,zero_volume_minute_count,sublot_volume_minute_count,minute_internal_gap_count,minute_edge_or_whole_session_gap_count:missing_minute_observations-minute_internal_gap_count,missing_or_zero_volume_minute_count:zero_volume_minute_count};
}
const buy=p=>round(Math.ceil((p+Math.max(.05,p*.01)-1e-8)/.05)*.05);
const sell=p=>round(Math.floor((p-Math.max(.05,p*.01)+1e-8)/.05)*.05);
export function simulateCandleVariant(dataset,dates,variant,coverage,evidence,config,charges,summarizeSignals){
  const days=new Set(dates),spot=dataset.spot.filter(b=>days.has(date(b.timestamp)));
  const decisions=new Map(dataset.decisions.filter(d=>d.variant_id===variant&&days.has(date(d.timestamp))).map(d=>[d.timestamp,d]));
  const contracts=new Map(dataset.contracts.map(c=>[c.symbol,{c,bars:new Map((c.minute_bars??[]).filter(r=>days.has(date(r[0]))).map(r=>[Date.parse(r[0]),r]))}]));
  const signals=summarizeSignals(spot,decisions),hypothetical_buy_ce=signals.executable_buy_ce,hypothetical_buy_pe=signals.executable_buy_pe;
  signals.executable_buy_ce=0;signals.executable_buy_pe=0;signals.executable_no_trade=signals.decision_count;
  let equity=config.initial_capital,peak=equity,drawdown=0,fees=0,unresolved=0,rejected=0,dailyLoss=0,day=null,lastExit=-Infinity,blocked=false,missing_required_minute_events=0;
  const trades=[],events=[];
  const event=(timestamp,status,reason,extra={})=>{if(events.length<500)events.push({timestamp,status,reason,...extra});};
  const fail=(timestamp,reason,extra={})=>{unresolved++;missing_required_minute_events++;event(timestamp,'UNRESOLVED',reason,extra);};
  // Replay proposals in publication order within their evidence session, not
  // input order; delayed research cannot reserve a position ahead of an
  // earlier available proposal. Missing decisions still count independently.
  const opportunities=spot.filter(b=>time(b.timestamp)<'15:10').sort((a,b)=>date(a.timestamp).localeCompare(date(b.timestamp))||Date.parse(decisions.get(a.timestamp)?.available_at??a.timestamp)-Date.parse(decisions.get(b.timestamp)?.available_at??b.timestamp)||a.timestamp.localeCompare(b.timestamp));
  for(const b of opportunities){
    const t=b.timestamp;
    if(date(t)!==day){day=date(t);dailyLoss=0;}
    const d=decisions.get(t);
    if(!d){event(t,'MISSING_DECISION','No recorded variant decision');continue;}
    if(d.verdict==='NO_TRADE')continue;
    if(blocked)break;
    const dt=Date.parse(t),avail=Date.parse(d.available_at);
        // A minute close at T records [T-1m,T]. Entry at a full minute OPEN
    // not preceding publication. Never scan forward over a missing required slot.
    const start=Math.ceil(Math.max(dt,avail)/MINUTE)*MINUTE,entryClose=start+MINUTE,cutoff=Date.parse(day+'T'+config.entry_cutoff+':00+05:30');
    if(start<lastExit){rejected++;event(t,'REJECTED','One position already open',{contract:d.contract});continue;}
    if(start>=cutoff||date(iso(start))!==day){rejected++;event(t,'REJECTED','Decision unavailable before entry cutoff',{contract:d.contract});continue;}
    const {c,bars}=contracts.get(d.contract),q=bars.get(entryClose),qty=c.lot_size;
    if(!q||q[5]<qty){fail(iso(entryClose),'Missing entry minute or recorded volume below one lot',{contract:d.contract});continue;}
    const entry=buy(q[1]),stopFill=sell(d.stop_loss),targetFill=sell(d.target);
    const cost=round(entry*qty+charges(entry*qty,entry*qty)),risk=round((entry-stopFill)*qty+charges(entry*qty,stopFill*qty)),reward=round((targetFill-entry)*qty-charges(entry*qty,targetFill*qty));
    let reason=null;
    if(!(stopFill>0&&d.stop_loss<q[1]&&d.stop_loss<entry&&entry<d.target))reason='Invalid or already breached absolute stop/target';
    else if(cost>config.position_max)reason='All-in estimated cost exceeds ₹2,000';
    else if(cost>equity)reason='Insufficient isolated research cash';
    else if(!(risk>0&&risk<=config.daily_risk_max&&dailyLoss+risk<=config.daily_risk_max))reason='₹700 planned risk or daily gross-loss budget exceeded';
    else if(reward<=0)reason='No positive estimated net reward after charges';
    if(reason){rejected++;event(iso(start),'REJECTED',reason,{contract:d.contract,estimated_total_cost:cost});continue;}
    event(iso(start),'ENTRY','Estimated next full minute open with adverse slippage',{contract:d.contract,all_in_cost:cost,estimated:true});
    let exit=null;
    for(let close=entryClose;close<=cutoff;close+=MINUTE){
      const row=bars.get(close);
      if(!row||row[5]<qty){fail(iso(close),'Missing exit-path minute or recorded volume below one lot',{contract:d.contract});blocked=true;break;}
      const [,o,h,l,p]=row;
      // Stop first even when both thresholds are observed within one bar;
      // adverse gap uses actual open, target never receives favorable gap credit.
      let why=null,base=null;
      if(l<=d.stop_loss){why='STOP';base=Math.min(o,d.stop_loss);}
      else if(h>=d.target){why='TARGET';base=d.target;}
      else if(close===cutoff){why='TIME';base=p;}
      if(why){const price=sell(base);if(!positive(price)){fail(iso(close),'Observed minute cannot support positive adverse-slippage exit',{contract:d.contract});blocked=true;}else exit={close,row,price,why};break;}
    }
    if(!exit){if(!blocked){fail(iso(cutoff),'No observed exit by cutoff',{contract:d.contract});blocked=true;}break;}
    lastExit=exit.close;
    const fee=charges(entry*qty,exit.price*qty),net=round((exit.price-entry)*qty-fee);
    equity=round(equity+net);peak=Math.max(peak,equity);drawdown=Math.max(drawdown,peak-equity);dailyLoss+=Math.max(0,-net);fees+=fee;
    trades.push({estimated:true,variant_id:variant,contract:c.symbol,expiry:c.expiry,quantity:qty,decision_at:t,entry_at:iso(start),entry_price:entry,exit_at:iso(exit.close),exit_price:exit.price,exit_reason:exit.why,net_pnl:net,fees:fee,all_in_cost:cost,planned_net_risk:risk,entry_minute:q,exit_minute:exit.row});
    event(iso(exit.close),'EXIT',exit.why,{contract:c.symbol,estimated:true});
  }
  const wins=trades.filter(t=>t.net_pnl>0),losses=trades.filter(t=>t.net_pnl<0),grossWins=wins.reduce((s,t)=>s+t.net_pnl,0),grossLoss=-losses.reduce((s,t)=>s+t.net_pnl,0);
  return {metrics:{initial_capital:config.initial_capital,ending_capital:equity,trades:trades.length,net_pnl:round(equity-config.initial_capital),fees:round(fees),win_rate:trades.length?wins.length/trades.length:null,profit_factor:grossLoss?grossWins/grossLoss:null,expectancy:trades.length?round((equity-config.initial_capital)/trades.length):null,max_drawdown:round(drawdown),unresolved,rejected,...signals,hypothetical_buy_ce,hypothetical_buy_pe,...coverage,...evidence,missing_required_minute_events,complete:!blocked&&unresolved===0&&evidence.usable_volume_minute_count>0&&(dataset.provenance==='synthetic_fixture'||coverage.coverage_complete)},trades,events,events_truncated:events.length>=500};
}

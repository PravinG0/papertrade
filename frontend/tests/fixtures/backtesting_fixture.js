// TEST ONLY — invented prices and decisions, not a production import, demo or strategy result.
const round=(v)=>Math.round((v+Number.EPSILON)*100)/100;
export function createFixtureDataset(){
  const dates=['2026-12-28','2026-12-29','2026-12-30','2026-12-31'];const spot=[],bars=[],decisions=[];
  for(const [i,date] of dates.entries()){
    for(let slot=0;slot<6;slot++){
      const timestamp=`${date}T09:${String(20+slot*5).padStart(2,'0')}:00+05:30`,price=25000+i*20+slot*3;
      spot.push({timestamp,open:price-2,high:price+3,low:price-3,close:price});
      const bid=slot===2?(i===2?13:24):20;const ask=round(bid+.10);bars.push({timestamp,open:bid,high:ask+.2,low:bid-.2,close:bid,bid,ask,bid_qty:1000,ask_qty:1000});
      for(const variant_id of ['baseline','candidate_a'])decisions.push({timestamp,available_at:timestamp,variant_id,verdict:slot===0&&(variant_id==='baseline'||i!==2)?'BUY CE':'NO_TRADE',...(slot===0&&(variant_id==='baseline'||i!==2)?{contract:'NIFTY05JAN2725000CE',stop_loss:15,target:23}:{}),reasoning:'Synthetic fixture decision only'});
    }
  }
  return {schema_version:1,provenance:'synthetic_fixture',source:'Synthetic demonstration data — not historical market evidence',spot,contracts:[{symbol:'NIFTY05JAN2725000CE',expiry:'2027-01-05',strike:25000,option_type:'CE',lot_size:65,bars}],decisions};
}

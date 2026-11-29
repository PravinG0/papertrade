// One shared browser socket owned by App. Subscriptions are display-only and
// do not request new broker subscriptions or authorize trading.
import {useEffect,useState} from 'react';
const subscriptions = new Map();
let serial = 0;
let send = null;
const listeners = new Set();
const key = q => `${q.exchange}:${q.token}:${q.symbol}`;
const collect = () => [...new Map([...subscriptions.values()].flat().map(q => [key(q),q])).values()].slice(0,125);
function publish(){ if(send) send({type:'MARKET_SUBSCRIBE',contracts:collect()}); }
export function setMarketSender(fn){send=fn;publish();}
export function receiveMarketQuotes(rows){
  const now=Date.now();
  const values=new Map((Array.isArray(rows)?rows:[]).map(q=>[key(q),{...q,receivedAt:now}]));
  listeners.forEach(fn=>fn(values));
}
export function useMarketQuotes(contracts,enabled=true){
  const spec=JSON.stringify(enabled?contracts.filter(c=>c?.exchange&&c?.token&&c?.symbol).map(c=>({exchange:c.exchange,token:String(c.token),symbol:c.symbol})):[]);
  const [quotes,setQuotes]=useState(new Map());
  useEffect(()=>{
    const id=++serial;subscriptions.set(id,JSON.parse(spec));listeners.add(setQuotes);publish();
    const timer=setInterval(()=>setQuotes(prev=>new Map([...prev].filter(([,q])=>q.age_seconds+(Date.now()-q.receivedAt)/1000<=10))),1000);
    return()=>{clearInterval(timer);subscriptions.delete(id);listeners.delete(setQuotes);publish();};
  },[spec]);
  return quotes;
}
export function quoteIsFresh(q,now=Date.now()){
  if (!q || q.age_seconds == null || q.receivedAt == null) return false;
  const age=Number(q.age_seconds)+Math.max(0,now-q.receivedAt)/1000;
  return Number.isFinite(age)&&age>=-2&&age<=10;
}
export function stampQuote(q,now=Date.now()){return q?{...q,receivedAt:now}:q;}
export function hasStreamQuote(base,quotes){
  if(!base) return false;
  const q=quotes.get(key(base));
  if(!quoteIsFresh(q)) return false;
  const old=Date.parse(base.exchange_timestamp), incoming=Date.parse(q.exchange_timestamp);
  return Number.isFinite(incoming)&&(!Number.isFinite(old)||old<=incoming);
}
export function overlayQuote(base,quotes){
  if(!base) return base;
  if(hasStreamQuote(base,quotes)) return {...base,...quotes.get(key(base)),stale:false};
  return quoteIsFresh(base)?base:{...base,bid:null,ask:null,stale:true,transport:'stale'};
}

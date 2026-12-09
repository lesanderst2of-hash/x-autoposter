/* Shared display boundary: a provider queue state is not an actual X identity. */
export function publicationReceipt(row) {
  let result,target;
  try{result=JSON.parse(row.result_json);target=JSON.parse(row.payload_json).target;}
  catch{return {published:false,result:{status:'unknown',delivery_verified:false,x_url:null}};}
  let verified=false;
  if(row.status==='ready'&&result?.status==='published'&&result.delivery_verified===true
      &&result.account_id===target?.account_id&&result.channel_id===target?.channel_id
      &&typeof target?.account_id==='string'&&typeof target?.channel_id==='string'&&typeof result.x_url==='string'){
    try{const url=new URL(result.x_url),match=/^\/([A-Za-z0-9_]{1,30})\/status\/([1-9][0-9]{1,29})$/.exec(url.pathname);
      verified=url.protocol==='https:'&&!url.username&&!url.password&&!url.port&&!url.search&&!url.hash
        &&['x.com','twitter.com','www.x.com','www.twitter.com'].includes(url.hostname)&&Boolean(match)
        &&(!/^\d+$/.test(match[1])||match[1]===target.account_id);
    }catch{/* Missing or malformed identity is unknown. */}
  }
  const safe={...result,delivery_verified:verified,x_url:verified?result.x_url:null};
  if(result?.status==='published'&&!verified)safe.status='awaiting_delivery_receipt';
  return {published:verified,result:safe};
}

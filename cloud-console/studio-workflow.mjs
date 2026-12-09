/* One private write, followed by independent readback. Never retry a write. */
const canonical = value => JSON.stringify(value,(_,v)=>v&&typeof v==='object'&&!Array.isArray(v)
  ? Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])) : v);
const equal = (a,b) => canonical(a) === canonical(b);
export class WorkflowError extends Error {
  constructor(code) { super(code); this.code=code; }
}
function receipt(value,id) {
  if(!value || value.operation_id!==id || !value.draft?.id || !Number.isSafeInteger(value.draft.revision)
      || value.draft.revision<1 || typeof value.draft.text!=='string' || !Array.isArray(value.draft.claims))throw new WorkflowError('save_result_unknown');
  return value;
}
async function readSaved(service,saved,owner,input=null) {
  const data=await service.getDraftStatus({draft_id:saved.draft.id},owner),draft=data?.draft;
  if(!draft || draft.id!==saved.draft.id || draft.revision!==saved.draft.revision
      || draft.brief_id!==saved.draft.brief_id || draft.text!==saved.draft.text || !equal(draft.claims,saved.draft.claims)
      || input && (draft.brief_id!==input.brief_id || draft.text!==input.text
        || !equal(draft.claims,input.claims) || draft.revision!==input.expected_revision+1
        || input.draft_id!==null && draft.id!==input.draft_id || !equal(data.selection,input.selection))
      || !equal(data.selection,saved.selection))throw new WorkflowError('save_readback_mismatch');
  return {...data,operation_id:saved.operation_id,verification:{status:'verified',revision:draft.revision},
    next_action:'草稿已保存并读回，尚未审核、排期或发布。'};
}
export async function savedOperation(service,id,owner,input=null) {
  const result=await service.getOperation({operation_id:id},owner),op=result?.operation;
  if(!op || op.id!==id || op.status!=='complete' || !['create','revise'].includes(op.kind))throw new WorkflowError('operation_unconfirmed');
  return readSaved(service,receipt(op.response,id),owner,input);
}
export async function saveAndRead(service,input,owner) {
  let saved;
  try { saved=await service.saveDraft(input,owner); }
  catch(error) {
    // Validation errors have a definite non-write outcome. Unknown transport/commit
    // outcomes get one receipt lookup, never another INSERT or a fresh operation ID.
    if(error?.code && !['workbench_busy','operation_unconfirmed'].includes(error.code))throw error;
    return savedOperation(service,input.operation_id,owner,input);
  }
  return readSaved(service,receipt(saved,input.operation_id),owner,input);
}

import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const decisions = JSON.parse(readFileSync(new URL("./discord-decisions.json", import.meta.url)));
const request = JSON.parse(readFileSync(new URL("../../open-flow-approval/n8n/discord-approval.json", import.meta.url)));
const fixtures = {channel:"100000000000000001",bot:"100000000000000002",approver:"100000000000000003"};
function run(workflow, name, body, refs = {}) {
  const source = workflow.nodes.find(node => node.name === name).parameters.jsCode;
  const result = vm.runInNewContext("(function(){" + source + "})()", {
    $json: body,
    $: step => ({first:() => ({json:refs[step]})}),
  }, {timeout:2000});
  return result[0].json;
}

for (const scope of ["homelab_ai_access_read", "homelab_ai_access_read_write"]) {
  const body = {scope, channel_id:fixtures.channel,bot_id:fixtures.bot,approver_id:fixtures.approver, deadline: Math.floor(Date.now()/1000)+300,
                request_id:"11111111-2222-4333-8444-555555555555", message_id:"100000000000000004"};
  const validated = run(decisions,"Validate approval request",{body});
  const issued = run(request,"Build fixed approval poll",{body});
  assert.equal(validated.question,issued.poll.question.text);
  const poll = {id:body.message_id, channel_id:fixtures.channel, author:{id:fixtures.bot,bot:true},
    poll:{...issued.poll,answers:issued.poll.answers.map((answer,index)=>({...answer,answer_id:index+1})),
          results:{is_finalized:false}}};
  assert.throws(()=>run(decisions,"Verify poll identity",{...poll,channel_id:fixtures.bot},
                        {"Validate approval request":validated}), /did not match/);
  const frozenUnofficial = run(decisions,"Verify poll identity",poll,{"Validate approval request":validated});
  const humanVote = {users:[{id:fixtures.approver,bot:false}]};
  const strangers = {users:[{id:"100000000000000009",bot:false}]};
  const noVotes = {users:[]};
  const preVote = vote => run(decisions,"Read voter decision",noVotes,
                 {"Verify poll identity":frozenUnofficial,"Get Approve voters":vote});
  assert.equal(preVote(humanVote).decision,"pending");
  assert.equal(preVote(humanVote).finalize,true);
  assert.equal(preVote(strangers).finalize,false);
  const frozen = () => run(decisions,"Verify frozen poll",poll,{"Validate approval request":validated});
  const afterVote = (approve, reject = noVotes) => run(decisions,"Read frozen voter decision",reject,
                   {"Verify frozen poll":frozen(),"Get frozen Approve voters":approve});
  assert.equal(afterVote(humanVote).decision,"pending");
  poll.poll.results.is_finalized = true;
  assert.equal(afterVote(humanVote).decision,"approved");
  assert.equal(afterVote(humanVote,humanVote).decision,"rejected");
  const botVote = {users:[{id:fixtures.approver,bot:true}]};
  for (const invalidVote of [noVotes,strangers,botVote]) {
    assert.equal(afterVote(invalidVote).decision,"pending");
  }
}
console.log("n8n approval decision tests passed.");

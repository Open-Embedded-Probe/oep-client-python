from oep_client.conformance import Checks
from oep_client.conformance.dmseq_target import TargetDmseqChecks
from oep_client.conformance.dmseq_target_sample import SampleTargetDmseqAdapter
from oep_client.conformance.dmseq_target_model import TargetDmseqModel
from test_conformance_dmseq import setup as probe_setup


def setup():
    _,c,_=probe_setup();model=TargetDmseqModel(lambda:0,boot_id=17)
    return model,Checks(model.handle,c.reg,'virtual-resource-1'),SampleTargetDmseqAdapter(model)


def test_target_dmseq_logical_contracts_pass():
    _,c,a=setup();r=TargetDmseqChecks(c,a).run()
    assert r['status']=='passed',[(x['id'],x.get('error')) for x in r['checks'] if x['status']!='passed']
    assert len(r['checks'])==24 and not r['full_conformance']
    assert all(x['level']=='oep-interface' for x in r['checks'])


import pytest


@pytest.mark.parametrize('fault,case',[
    ('data1_after_data0','LENGTHS'),('presence_early','PRESENCE-BOUNDARY'),('presence_late','PRESENCE-BOUNDARY'),
    ('zero_ack','ZERO'),('foreign_wait','FOREIGN'),('invalid_m_ack','M'),('invalid_presence','CRC'),
    ('own_reemit','OWN-WORD'),('absent_kept','ABSENT-DISCARD'),('d_missing','ABSENT-DISCARD'),('d_sticky','ABSENT-DISCARD'),
    ('d_on_empty','EMPTY-KEEPS-D'),('queue_kept','GONE-WHILE-QUEUED'),('unplaced','NO-WAIT'),
    ('duplicate_input','DUPLICATE-INPUT'),('full_input_ack','BACKPRESSURE'),('empty_changes_a','EMPTY-ACK'),
    ('syn_retained','SEEDS'),('output_reverse','OUTPUT-ORDER'),('linked_input_reverse','LINKED'),
    ('unsure_discard','UNSURE-QUEUE'),('grace_short','UNSURE-EXPIRY'),('grace_long','UNSURE-EXPIRY'),
    ('d_before_gap','UNSURE-OVERFLOW'),('no_away','AWAY'),
])
def test_target_checker_detects_independent_faults(fault,case):
    model,c,a=setup();begin=model.target_begin;link=model.target_link_poll
    def faulty_begin(s,ack):
        begin(s,ack);target=model.target;service=target.service;publish=target.publish;write=target.write_output
        present=target.present;discard=target.discard_queue
        if fault=='presence_early':target.presence_ms=99
        if fault=='presence_late':target.presence_ms=101
        if fault=='grace_short':target.unsure_until=target.grace_ms-1
        if fault=='grace_long':target.unsure_until=target.grace_ms+1
        def broken_publish():
            if fault=='syn_retained' and not target.syn:target.syn=True
            if fault=='d_on_empty' and target.discarded and not target.payload:target.d=True
            if fault=='d_missing':target.d=False
            publish()
            if fault=='data1_after_data0' and len(target.payload)>=3:target.events[-2:]=target.events[-2:][::-1]
        def broken_service(advance):
            word=target.data0;old_a=target.a;old_answer=target.last_answer;was_d=target.d
            if fault=='foreign_wait' and word&128 and word!=target.word:
                target.now+=advance;target.events=[('read',4,word)];return
            if fault=='own_reemit' and word==target.word:
                target.now+=advance;target.events=[('read',4,word)];publish();return
            if fault=='zero_ack' and not word:target.data0=0x00f3_00|(target.s<<5)
            service(advance)
            if fault=='no_away' and advance>target.presence_ms:target.unsure_until=None
            ok=word and not word&128
            if fault=='invalid_m_ack' and ok and word&7>=3:target.s^=1
            elif fault=='invalid_presence' and ok and target.last_answer==old_answer:target.last_answer=target.now
            elif fault=='duplicate_input' and ok and (word&7) and (word>>4)&1==old_a:target.input.extend(word.to_bytes(4,'little')[1:1+(word&7)])
            elif fault=='full_input_ack' and ok and word&7 and len(target.input)==2:target.a=(word>>4)&1
            elif fault=='empty_changes_a' and ok and not word&7:target.a=(word>>4)&1
            elif fault=='d_sticky' and was_d and target.payload:target.d=True;publish()
            elif fault=='output_reverse' and target.payload==b'123456':target.payload=target.payload[::-1];publish()
        def broken_write(data):
            if fault=='absent_kept' and not present():target.output.extend(data);return len(data)
            if fault=='unsure_discard' and target.mode()=='unsure':target.note_gap();return 0
            value=write(data)
            if fault=='d_before_gap' and target.gaps and target.gaps[-1]==len(target.output)>0:target.gaps=[0]+target.gaps
            if fault=='unplaced' and not present():target.data0=0;target.events.append(('write',4,0))
            return value
        def broken_discard():
            if fault=='queue_kept':return
            discard()
        target.publish=broken_publish;target.service=broken_service;target.write_output=broken_write;target.discard_queue=broken_discard
        if fault=='syn_retained':pass
    def broken_link(rid):
        result=link(rid)
        if fault=='linked_input_reverse':result['target']['input']=result['target']['input'][::-1]
        return result
    model.target_begin=faulty_begin;model.target_link_poll=broken_link
    r=TargetDmseqChecks(c,a).run();row=next(x for x in r['checks'] if x['id']=='OEP-DMSEQ-TARGET-'+case)
    assert row['status']=='failed',r['checks']


@pytest.mark.parametrize('invalid',['scope','presence','grace','capacity','registry'])
def test_target_preflight_blocks(invalid):
    _,c,a=setup()
    if invalid=='scope':a.reset_scope='physical'
    elif invalid=='presence':a.presence_ms=99
    elif invalid=='grace':a.grace_ms=999
    elif invalid=='capacity':a.input_capacity=3
    else:c.reg['interface'][3]['names']['mechanism'].pop('dmseq')   # a SPEC without dmseq
    r=TargetDmseqChecks(c,a).run();assert r['checks'][0]['status']=='failed'
    assert all(x['status']=='blocked' for x in r['checks'][1:]) and not a.trace


@pytest.mark.parametrize('method,args',[
    ('target_begin',(True,1)),('target_begin',(0,2)),
    ('target_host_word',(-1,)),('target_host_word',(True,)),('target_service',(-1,)),
    ('target_service',(1.5,)),('target_read_input',(-1,)),('target_write_output',('x',)),
])
def test_target_controls_reject_invalid_without_mutation(method,args):
    model,_,_=setup();model.target_begin(0,1);before=model.target_state()
    with pytest.raises(ValueError):getattr(model,method)(*args)
    assert model.target_state()==before

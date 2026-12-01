"""Independent target-side dmseq conformance: the target never waits; presence (there / not known / not there) by logical time."""
from . import require
from .dmseq import crc_reference, reply_word, DmseqChecks


class TargetDmseqChecks:
    def __init__(self,checks,adapter):self.c,self.a=checks,adapter
    @staticmethod
    def frame(s,a,syn,d,data):
        prefix=bytes((128|(s<<5)|(a<<4)|(int(syn)<<3)|(int(d)<<6)|len(data),))+data
        raw=(prefix+bytes((crc_reference(prefix),))).ljust(8,b'\0')
        return int.from_bytes(raw[:4],'little'),int.from_bytes(raw[4:],'little')
    def emitted(self,s,a,syn,d,data,read=None):
        state=self.a.state();d0,d1=self.frame(s,a,syn,d,data)
        expected=[] if read is None else [('read',4,read)]
        if len(data)>=3:expected.append(('write',5,d1))
        expected.append(('write',4,d0))
        require(state['events']==expected and state['data0']==d0,'target frame order/CRC/flags')
        if len(data)>=3:require(state['data1']==d1,'target DATA1 bytes')
        require((state['s'],state['a'],state['syn'],state['d'],state['payload'])==(s,a,syn,d,data),'target framing state')
        return state
    def answer(self,word,*expect,advance=0):
        self.a.host_word(word);self.a.service(advance);return self.emitted(*expect,read=word)
    def present(self,s=0,a=1):
        """begin(s, a) and the host's empty answer to its SYN frame: the host there, an empty frame placed."""
        self.a.begin(s,a);self.emitted(s,a,True,False,b'');return self.answer(reply_word(s,0),1-s,a,False,False,b'')
    def begin_empty(self):
        for s,a in ((0,0),(0,1),(1,0),(1,1)):
            self.a.begin(s,a);state=self.emitted(s,a,True,False,b'')
            require(not state['present'] and state['mode']=='unsure','begin() not leaving it not known')
    def lengths(self):
        for n in range(7):
            data=bytes(range(n));self.present()
            require(self.a.write_output(data)==n,'write while the host is there')
            self.answer(reply_word(1,0),0,1,False,False,data)
    def seeds(self):
        for s,a in ((0,0),(0,1),(1,0),(1,1)):
            self.a.begin(s,a);self.emitted(s,a,True,False,b'')
            self.answer(reply_word(s,1-a,b'y'),1-s,1-a,False,False,b'')
            require(self.a.state()['input']==b'y','target input/initial H')
    def invalid(self,kind):
        self.present();original=self.a.state();own=original['data0']
        if kind=='FOREIGN':words=[0xffffffff,own^256]
        elif kind=='M':words=[m for m in range(3,8)]
        elif kind=='K':words=[reply_word(0,0,b'x')]
        elif kind=='ZERO':words=[0]
        else:
            words=[]
            for n in range(3):
                word=reply_word(1,0,b'xy'[:n])
                words += [word^(1<<(8*(n+1)+bit)) for bit in range(8)]
        for word in words:
            state=self.answer(word,1,1,False,False,b'',advance=1)   # time moves: a refreshed presence would show
            require(state['input']==b'' and state['last_answer']==original['last_answer'],'invalid answer accepted or taken as the host there')
    def own_word(self):
        self.present();before=self.a.state();self.a.service(5);after=self.a.state()
        require(after['events']==[('read',4,before['data0'])],'target placed its frame again over its own word')
    def absent(self,s=0,a=1):
        """begin(s, a) and the grace run out unanswered, the target looking all along: no host there."""
        self.a.begin(s,a)
        for _ in range(self.a.grace_ms//50):self.a.service(50)
        require(self.a.state()['mode']=='absent','not known past the grace')
    def absent_discard(self):
        self.absent();require(self.a.write_output(b'lost')==0,'a write kept while no host is there')
        state=self.a.state();require(state['output']==b'' and state['payload']==b'' and state['discarded'],'discard not noted')
        self.answer(reply_word(0,0),1,1,False,False,b'')
        require(self.a.write_output(b'abc')==3,'write after the host came')
        self.answer(reply_word(1,0),0,1,False,True,b'abc')          # D on the first data frame after the discard
        require(self.a.write_output(b'de')==2,'second write')
        self.answer(reply_word(0,0),1,1,False,False,b'de')          # D once only
    def empty_keeps_d(self):
        self.absent();self.a.write_output(b'x')                     # discarded
        self.answer(reply_word(0,0),1,1,False,False,b'')            # an empty frame does not carry D
        self.answer(reply_word(1,0),0,1,False,False,b'')
        self.a.write_output(b'y');self.answer(reply_word(0,0),1,1,False,True,b'y')
    def presence_boundary(self):
        self.present();self.a.service(99)
        require(self.a.state()['present'] and self.a.write_output(b'a')==1,'host taken as gone before 100 ms')
        self.a.service(1)
        require(not self.a.state()['present'] and self.a.write_output(b'b')==0,'host still taken as there at 100 ms')
    def gone_while_queued(self):
        self.present();require(self.a.write_output(b'abcdef')==6,'queue');self.answer(reply_word(1,0),0,1,False,False,b'abcdef')
        require(self.a.write_output(b'ghi')==3,'queued behind the placed frame')
        self.a.service(100);state=self.a.state()
        require(state['output']==b'' and state['discarded'] and state['payload']==b'abcdef','queued bytes kept after the host went')
        self.answer(reply_word(0,0),1,1,False,False,b'')            # a later host: the placed frame got through
        self.a.write_output(b'j');self.answer(reply_word(1,0),0,1,False,True,b'j')
    def no_wait(self):
        self.absent()
        for _ in range(3):
            require(self.a.write_output(b'zz')==0,'absent write');state=self.a.state()
            require(state['data0']==self.frame(0,1,True,False,b'')[0],'frame left unplaced')
    def unsure_queue(self):
        self.a.begin(0,1);require(self.a.write_output(b'abc')==3,'a write not queued while not known')
        state=self.a.state();require(state['output']==b'abc' and not state['discarded'],'queued bytes while not known')
        self.answer(reply_word(0,0),1,1,False,False,b'abc')         # the host came: queued bytes go, no D
    def unsure_expiry(self):
        self.a.begin(0,1);self.a.write_output(b'abc')
        for _ in range(self.a.grace_ms//50-1):self.a.service(50)
        self.a.service(49);state=self.a.state()
        require(state['mode']=='unsure' and state['output']==b'abc','grace ended early')
        self.a.service(1);state=self.a.state()
        require(state['mode']=='absent' and state['output']==b'' and state['discarded'],'queued bytes kept past the grace')
        self.answer(reply_word(0,0),1,1,False,False,b'')
        self.a.write_output(b'd');self.answer(reply_word(1,0),0,1,False,True,b'd')
    def unsure_overflow(self):
        self.a.begin(0,1);require(self.a.write_output(b'12345678')==6,'what does not fit not discarded while not known')
        self.answer(reply_word(0,0),1,1,False,False,b'123456')      # before the discard: no D
        self.answer(reply_word(1,0),0,1,False,False,b'')
        self.a.write_output(b'x');self.answer(reply_word(0,0),1,1,False,True,b'x')   # D on the first byte after it
    def away(self):
        self.present();self.a.service(self.a.presence_ms+1);state=self.a.state()
        require(state['mode']=='unsure' and self.a.write_output(b'ab')==2,'a target back from away took the host as gone')
        self.answer(reply_word(1,0),0,1,False,False,b'ab')
        self.a.service(self.a.presence_ms)
        require(self.a.state()['mode']=='absent','away of exactly presence_ms taken as away (the host went)')
    def duplicate_input(self):
        self.present()
        self.answer(reply_word(1,0,b'ab'),0,0,False,False,b'');require(self.a.read_input(2)==b'ab','first target input')
        self.answer(reply_word(0,0,b'ab'),1,0,False,False,b'');require(self.a.state()['input']==b'','duplicate H delivered twice')
        self.answer(reply_word(1,1,b'ab'),0,1,False,False,b'');require(self.a.read_input(2)==b'ab','new H with identical bytes was lost')
    def backpressure(self):
        self.present()
        self.answer(reply_word(1,0,b'ab'),0,0,False,False,b'')
        self.answer(reply_word(0,1,b'cd'),1,0,False,False,b'')
        require(self.a.state()['input']==b'ab','full input overwritten')
        require(self.a.read_input(1)==b'a','input drain prefix')
        self.answer(reply_word(1,1,b'cd'),0,0,False,False,b'')
        require(self.a.read_input(1)==b'b','insufficient input space consumed partial frame')
        self.answer(reply_word(0,1,b'cd'),1,1,False,False,b'')
        require(self.a.read_input(2)==b'cd','input retry after space recovery')
    def empty_ack(self):
        self.present();self.answer(reply_word(1,0),0,1,False,False,b'')
        require(self.a.state()['input']==b'','empty M changed A or delivered data')
    def output_order(self):
        self.present();require(self.a.write_output(b'1234567')==6,'explicit output queue capacity')
        self.answer(reply_word(1,0),0,1,False,False,b'123456')
        require(self.a.state()['output']==b'','queued output not moved as prefix')
    def linked(self):
        probe=DmseqChecks(self.c,self.a.probe)
        probe.specs={fn:next(s for s in self.c.reg['interface'] if s['name']==name and s['revision']==1) for fn,name in self.a.probe.selection.items()}
        probe.operations={fn:{op['name']:op['code'] for op in spec['op']} for fn,spec in probe.specs.items()}
        probe.fresh()
        with self.c.holding(3000) as sid:
            rid=probe.opened(sid,'dmseq');probe.write(sid,rid,b'abcd',0,4);self.a.begin(0,1)
            joint=self.a.link_poll(rid)
            require(joint['target']['input']==b'ab' and joint['target']['a']==0 and joint['target']['s']==1 and joint['target']['present'],'linked first target input/ack')
            require(joint['probe']['streams'][rid]['tx']==b'cd' and joint['probe']['protocols'][rid]['pending']==b'ab','linked first probe pending')
            require(self.a.write_output(b'x')==1,'linked write while the probe answers')
            joint=self.a.link_poll(rid)
            require(joint['target']['input']==b'ab' and joint['target']['a']==0 and joint['probe']['protocols'][rid]['pending']==b'cd','linked full input falsely acknowledged')
            require(self.a.read_input(2)==b'ab','linked input read order');joint=self.a.link_poll(rid)
            require(joint['target']['input']==b'cd' and joint['target']['a']==1,'linked pending retry after space recovery')
            joint=self.a.link_poll(rid)
            require(not joint['probe']['protocols'][rid]['pending'] and joint['probe']['streams'][rid]['data']==b'x','linked final ack/output')
            probe.read_all(rid,b'x')
    def run(self):
        start=len(self.c.results)
        def context():
            require(self.a.reset_scope=='logical-model' and self.a.reference and self.a.presence_ms==100 and self.a.grace_ms==1000 and self.a.input_capacity==2 and self.a.output_capacity==6,'explicit logical target presence/capacity contract')
            spec=next(s for s in self.c.reg['interface'] if s['name']=='oep.target.console' and s['revision']==1)
            require('dmseq' in spec['names']['mechanism'],'selected SPEC lacks dmseq');self.c.confirm();self.c.identity()
        self.c.check('OEP-DMSEQ-TARGET-CONTEXT','dmseq target rules and presence; explicit logical fixture',context)
        if self.c.results[-1]['status']!='passed':self.c.abort=True
        cases=[('BEGIN',self.begin_empty),('LENGTHS',self.lengths),('SEEDS',self.seeds)]
        cases += [(kind,lambda kind=kind:self.invalid(kind)) for kind in ('FOREIGN','M','K','CRC','ZERO')]
        cases += [('OWN-WORD',self.own_word),('ABSENT-DISCARD',self.absent_discard),('EMPTY-KEEPS-D',self.empty_keeps_d),('PRESENCE-BOUNDARY',self.presence_boundary),('GONE-WHILE-QUEUED',self.gone_while_queued),('NO-WAIT',self.no_wait),('UNSURE-QUEUE',self.unsure_queue),('UNSURE-EXPIRY',self.unsure_expiry),('UNSURE-OVERFLOW',self.unsure_overflow),('AWAY',self.away),('DUPLICATE-INPUT',self.duplicate_input),('BACKPRESSURE',self.backpressure),('EMPTY-ACK',self.empty_ack),('OUTPUT-ORDER',self.output_order)]
        cases += [('LINKED',self.linked)]
        for name,case in cases:
            first=len(self.a.trace);self.c.check('OEP-DMSEQ-TARGET-'+name,'dmseq target rules 0..3 and presence',case);self.c.results[-1]['adapter_trace']=self.a.trace[first:]
        rows=self.c.results[start:]
        return {'status':'passed' if all(r['status']=='passed' for r in rows) else 'failed','checks':rows,'adapter_trace':self.a.trace,'observed':self.c.observed,'full_conformance':False,
                'scope':'logical target-side dmseq with 100 ms presence, 1 s grace and two-byte input capacity',
                'clock':'explicit logical milliseconds; no physical timing claim',
                'probe_adapter_trace':self.a.probe.trace,
                'unchecked':['physical elapsed time and interrupt-disabled clock','target firmware integration','other queue capacities','waiting at the host pace when the queue is full','resync/D/framing OEP marks']}

"""Target-side dmseq simulator with explicit logical time; no device transport."""
import copy
from .dmseq_model import DmseqModel, checksum


class Target:
    """A dmseq target as target-console-dmseq's target rules describe it: it never waits, always has a frame placed
    (data or empty) and decides whether a host is there - there for presence_ms after its last valid answer; not known
    after begin() and after it was itself away (a service advance over presence_ms while there) until a valid answer or
    grace_ms; else not there. Writes are discarded while not there, queued while not known (what does not fit
    discarded); D goes on the first data frame after a discard, frames end at the discard."""
    presence_ms=100
    grace_ms=1000
    input_capacity=2
    output_capacity=6
    def __init__(self,s,a):
        self.s=s;self.a=a;self.syn=True;self.d=False;self.gaps=[];self.payload=b''
        self.now=0;self.last_answer=None;self.unsure_until=self.grace_ms;self.data0=0;self.data1=0xdeadbeef
        self.input=bytearray();self.output=bytearray();self.events=[];self.publish()
    def mode(self):
        if self.unsure_until is not None:return 'unsure' if self.now<self.unsure_until else 'absent'
        return 'present' if self.last_answer is not None and self.now-self.last_answer<self.presence_ms else 'absent'
    def present(self):return self.mode()=='present'
    @property
    def discarded(self):return bool(self.gaps)
    def publish(self):
        head=bytes((128|(self.s<<5)|(self.a<<4)|(int(self.syn)<<3)|(int(self.d)<<6)|len(self.payload),))+self.payload
        raw=(head+bytes((checksum(head),))).ljust(8,b'\0')
        if len(self.payload)>=3:self.data1=int.from_bytes(raw[4:],'little');self.events.append(('write',5,self.data1))
        self.word=int.from_bytes(raw[:4],'little');self.data0=self.word;self.events.append(('write',4,self.word))
    def note_gap(self):
        if not self.gaps or self.gaps[-1]!=len(self.output):self.gaps.append(len(self.output))
    def discard_queue(self):
        if self.output:self.output.clear();self.gaps=[0]
    def next_payload(self):
        """The queue's head up to 6 bytes, ending at the next discard; D when a discard comes right before it."""
        d=bool(self.gaps) and self.gaps[0]==0 and bool(self.output)
        if d:self.gaps.pop(0)
        end=min(6,len(self.output),self.gaps[0] if self.gaps else 6)
        self.payload=bytes(self.output[:end]);del self.output[:end];self.gaps=[g-end for g in self.gaps];self.d=d
    def service(self,advance):
        if advance>self.presence_ms and self.present():self.unsure_until=self.now+advance+self.grace_ms   # away: not known
        self.now+=advance;self.events=[('read',4,self.data0)];word=self.data0
        if self.mode()=='absent':self.discard_queue()         # the host went away, or the grace ran out: discarded (D)
        if word&128:
            if word!=self.word:self.publish()                # rule 0: a word of the host's turn that is not ours
            return
        if word:
            n=word&7;raw=word.to_bytes(4,'little')
            if n<=2 and checksum(raw[:1+n])==raw[1+n] and (word>>5)&1==self.s:
                h=(word>>4)&1
                if n and h!=self.a and len(self.input)+n<=self.input_capacity:self.input.extend(raw[1:1+n]);self.a=h
                self.s^=1;self.syn=False;self.last_answer=self.now;self.unsure_until=None
                self.next_payload();self.publish();return
        self.publish()                                       # 0 is no answer; an invalid answer or K != S: the same frame
    def write_output(self,data):
        mode=self.mode()
        if mode=='absent':
            self.discard_queue()
            if data:self.note_gap()
            return 0
        count=min(len(data),self.output_capacity-len(self.output));self.output.extend(data[:count])
        if mode=='unsure' and count<len(data):self.note_gap()   # not known: never waits, what does not fit is discarded
        return count
    def read_input(self,count):
        value=bytes(self.input[:count]);del self.input[:len(value)];return value
    def state(self):
        state={key:bytes(value) if isinstance(value,bytearray) else copy.deepcopy(value) for key,value in vars(self).items()}
        state['present']=self.present();state['mode']=self.mode();state['discarded']=self.discarded;return state


class TargetDmseqModel(DmseqModel):
    def __init__(self,*args,**kwargs):super().__init__(*args,**kwargs);self.target=None
    def target_begin(self,s,a):
        if type(s)is not int or s not in (0,1) or type(a)is not int or a not in (0,1):raise ValueError('explicit S/A bits required')
        self.target=Target(s,a)
    def target_state(self):
        if self.target is None:raise ValueError('target fixture not begun')
        return self.target.state()
    def target_host_word(self,word):
        if self.target is None or type(word)is not int or not 0<=word<=0xffffffff:raise ValueError('begun fixture and u32 host word required')
        self.target.data0=word
    def target_service(self,advance):
        if self.target is None or type(advance)is not int or advance<0:raise ValueError('begun fixture and nonnegative logical advance required')
        self.target.service(advance)
    def target_write_output(self,data):
        if self.target is None or not isinstance(data,bytes):raise ValueError('begun fixture and bytes output required')
        return self.target.write_output(data)
    def target_read_input(self,count):
        if self.target is None or type(count)is not int or count<0:raise ValueError('begun fixture and nonnegative input count required')
        return self.target.read_input(count)
    def target_link_poll(self,rid):
        if self.target is None or rid not in self.extension.protocols:raise ValueError('begun fixture and live dmseq stream required')
        self.mailbox_frame(rid,self.target.data0,self.target.data1);self.mailbox_poll(rid)
        self.target.data0=self.extension.mailboxes[rid]['data0'];self.target.service(0)
        return {'target':self.target.state(),'probe':self.dmseq_state()}

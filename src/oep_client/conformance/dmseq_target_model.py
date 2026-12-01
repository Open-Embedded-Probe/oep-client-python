"""Target-side dmseq simulator with explicit logical time; no device transport."""
import copy
from .dmseq_model import DmseqModel, checksum


class Target:
    """A dmseq target as target-console-dmseq's target rules describe it: it never waits, always has a frame placed
    (data or empty), takes a host as there for presence_ms after its last valid answer, discards writes while none is
    and sets D on the first data frame after a discard."""
    presence_ms=100
    input_capacity=2
    output_capacity=6
    def __init__(self,s,a):
        self.s=s;self.a=a;self.syn=True;self.d=False;self.discarded=False;self.payload=b''
        self.now=0;self.last_answer=None;self.data0=0;self.data1=0xdeadbeef
        self.input=bytearray();self.output=bytearray();self.events=[];self.publish()
    def present(self):
        return self.last_answer is not None and self.now-self.last_answer<self.presence_ms
    def publish(self):
        head=bytes((128|(self.s<<5)|(self.a<<4)|(int(self.syn)<<3)|(int(self.d)<<6)|len(self.payload),))+self.payload
        raw=(head+bytes((checksum(head),))).ljust(8,b'\0')
        if len(self.payload)>=3:self.data1=int.from_bytes(raw[4:],'little');self.events.append(('write',5,self.data1))
        self.word=int.from_bytes(raw[:4],'little');self.data0=self.word;self.events.append(('write',4,self.word))
    def discard_queue(self):
        if self.output:self.output.clear();self.discarded=True
    def service(self,advance):
        self.now+=advance;self.events=[('read',4,self.data0)];word=self.data0
        if not self.present():self.discard_queue()          # the host went away while bytes waited: discarded (D)
        if word&128:
            if word!=self.word:self.publish()                # rule 0: a word of the host's turn that is not ours
            return
        if word:
            n=word&7;raw=word.to_bytes(4,'little')
            if n<=2 and checksum(raw[:1+n])==raw[1+n] and (word>>5)&1==self.s:
                h=(word>>4)&1
                if n and h!=self.a and len(self.input)+n<=self.input_capacity:self.input.extend(raw[1:1+n]);self.a=h
                self.s^=1;self.syn=False;self.last_answer=self.now
                self.payload=bytes(self.output[:6]);del self.output[:len(self.payload)]
                self.d=bool(self.payload) and self.discarded
                if self.payload:self.discarded=False
                self.publish();return
        self.publish()                                       # 0 is no answer; an invalid answer or K != S: the same frame
    def write_output(self,data):
        if not self.present():
            if data:self.discarded=True
            return 0
        count=min(len(data),self.output_capacity-len(self.output));self.output.extend(data[:count]);return count
    def read_input(self,count):
        value=bytes(self.input[:count]);del self.input[:len(value)];return value
    def state(self):
        state={key:bytes(value) if isinstance(value,bytearray) else copy.deepcopy(value) for key,value in vars(self).items()}
        state['present']=self.present();return state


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

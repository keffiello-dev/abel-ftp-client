import threading
import time
from .transfers import Cancelled

class RateLimiter:
    def __init__(self,clock=time.monotonic):
        self.clock=clock;self.condition=threading.Condition();self.budgets={}
    def set_limit(self,direction,bytes_per_second):
        if direction not in ('upload','download') or type(bytes_per_second) is not int or bytes_per_second<0:raise ValueError('Ongeldige snelheidslimiet.')
        with self.condition:
            self.budgets[direction]=[bytes_per_second,float(bytes_per_second),self.clock()];self.condition.notify_all()
    def acquire(self,direction,size,cancel):
        if size<0:raise ValueError('Ongeldig aantal bytes.')
        remaining=size
        with self.condition:
            while remaining:
                if cancel.is_set():raise Cancelled()
                budget=self.budgets.get(direction)
                if not budget or budget[0]==0:return
                rate,tokens,last=budget;now=self.clock()
                tokens=min(rate,tokens+max(0,now-last)*rate)
                take=min(remaining,int(tokens));remaining-=take
                budget[1]=tokens-take;budget[2]=now
                if remaining:self.condition.wait(min(.05,max(.001,(1-budget[1])/rate)))

class LimitedAdapter:
    def __init__(self,adapter,limiter,cancel):self.adapter=adapter;self.limiter=limiter;self.cancel=cancel
    def __getattr__(self,name):return getattr(self.adapter,name)
    def write_from(self,path,source,offset,progress):
        limiter=self.limiter;cancel=self.cancel
        class Source:
            def read(self,size=-1):
                data=source.read(min(size,65536) if size>=0 else 65536)
                limiter.acquire('upload',len(data),cancel);return data
        return self.adapter.write_from(path,Source(),offset,progress)
    def read_from(self,path,sink,offset,progress):
        limiter=self.limiter;cancel=self.cancel
        class Sink:
            def write(self,data):limiter.acquire('download',len(data),cancel);return sink.write(data)
        return self.adapter.read_from(path,Sink(),offset,progress)
    def read(self,path,sink,progress):return self.read_from(path,sink,0,progress)

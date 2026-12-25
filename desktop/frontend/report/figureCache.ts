// A cancelled decode retains its reservation until the browser closes the bitmap.
type Job={bytes:number;loading:boolean;cancelled:boolean
  start:(live:()=>boolean)=>Promise<void>;dispose:()=>void}
export class FigureCache{
  private queue:Job[]=[]
  private slots=new Set<Job>()
  bytes=0
  peakBytes=0
  peakSlots=0
  get size(){return this.slots.size}
  private free(job:Job){
    if(!this.slots.delete(job))return
    this.bytes-=job.bytes
    job.dispose()
    this.pump()
  }
  private pump(){
    while(this.queue.length&&this.slots.size<3){
      const job=this.queue[0]
      if(this.bytes+job.bytes>32*1024*1024)return
      this.queue.shift()
      this.slots.add(job)
      this.bytes+=job.bytes
      this.peakSlots=Math.max(this.peakSlots,this.size)
      this.peakBytes=Math.max(this.peakBytes,this.bytes)
      job.loading=true
      void job.start(()=>!job.cancelled).then(()=>{
        job.loading=false
        if(job.cancelled)this.free(job)
      },()=>{job.loading=false;this.free(job)})
    }
  }
  reserve(width:number,height:number,start:Job['start'],dispose:Job['dispose']){
    if(![width,height].every(n=>Number.isInteger(n)&&n>0&&n<=4096)||width*height>8000000)throw Error('场图尺寸无效')
    const job:Job={bytes:width*height*4,loading:false,cancelled:false,start,dispose}
    this.queue.push(job)
    this.pump()
    return ()=>{
      job.cancelled=true
      this.queue=this.queue.filter(j=>j!==job)
      if(!job.loading)this.free(job)
      this.pump()
    }
  }
}
export const figures=new FigureCache()

export class Lease {
  private serial=0
  private owner=''
  acquire(owner:string){
    if(this.owner)throw Error('视口正在使用')
    this.owner=owner
    const epoch=++this.serial
    const live=()=>this.owner===owner&&this.serial===epoch
    return {owner,epoch,live,release:()=>{if(live())this.owner=''}}
  }
}

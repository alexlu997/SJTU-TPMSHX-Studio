import {center,type Field} from './data'
import type {ColorMap,Limits} from './colormaps'
import type {Quantity,Scalars} from './scalars'
import {digest} from './mesh'

export type View={quantity:Quantity;phase:number;mode:number;k:number;camera:'iso'|'reset';axis:number;fraction:number}
export type ViewSpec=View&{format:'ViewSpec/v1';render_version:1;axes:string;z_m:number|null;independent:true;limits:Limits
  ports:true;arrows:false;detail:number;domain:number;smooth:boolean;map:ColorMap;zoom:1}
export type FigureRecord={seq:number;evidence_seq:number;fact_set_id:string;column:number;request_key:string;png_sha256:string
  view:ViewSpec;width:number;height:number;bytes:number}

export function mixedDimensions(dimensions:number[]):boolean{
  return dimensions.length===2&&dimensions[0]!==dimensions[1]
}
export function initialView(shape:number[],slice=false):View{
  return {quantity:'temperature',phase:0,mode:shape.length===3&&!slice?1:3,k:Math.floor((shape[2]??1)/2),
    camera:'iso',axis:1,fraction:.5}
}
export async function snapshot(f:Field,scalar:Scalars,v:View):Promise<ViewSpec>{
  const axes=await digest(new Uint8Array(f.axes[0].buffer as ArrayBuffer,0,f.axes.reduce((n,a)=>n+a.byteLength,0)))
  return {...v,format:'ViewSpec/v1',render_version:1,axes,z_m:f.axes[2]?center(f.axes[2],v.k)/1000:null,
    independent:true,limits:scalar.ranges[v.phase],map:'Turbo',smooth:false,ports:true,arrows:false,
    detail:0,domain:v.phase,zoom:1}
}
export function sameView(a:ViewSpec,b:ViewSpec){
  return Object.keys(a).every(k=>JSON.stringify(a[k as keyof ViewSpec])===JSON.stringify(b[k as keyof ViewSpec]))
}

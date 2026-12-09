import { useEffect, useRef, useState } from 'react';
import { AccessibilityInfo, Animated, AppState, StyleSheet } from 'react-native';
import * as Battery from 'expo-battery';
import { LinearGradient } from 'expo-linear-gradient';

export function AmbientBackground() {
  const position=useRef(new Animated.Value(0)).current;
  const [active,setActive]=useState(AppState.currentState==='active');
  const [reduced,setReduced]=useState(true);
  const [saving,setSaving]=useState(true);
  useEffect(()=>{
    let mounted=true;
    void AccessibilityInfo.isReduceMotionEnabled().then(v=>{if(mounted)setReduced(v);});
    void Battery.getPowerStateAsync().then(v=>{if(mounted)setSaving(v.lowPowerMode);}).catch(()=>{if(mounted)setSaving(false);});
    const motion=AccessibilityInfo.addEventListener('reduceMotionChanged',setReduced);
    const app=AppState.addEventListener('change',value=>setActive(value==='active'));
    const power=Battery.addLowPowerModeListener(value=>setSaving(value.lowPowerMode));
    return ()=>{mounted=false;motion.remove();app.remove();power.remove();};
  },[]);
  useEffect(()=>{
    if(!active||reduced||saving)return;
    const loop=Animated.loop(Animated.sequence([
      Animated.timing(position,{toValue:1,duration:22000,useNativeDriver:true}),
      Animated.timing(position,{toValue:0,duration:22000,useNativeDriver:true}),
    ]));
    loop.start();
    return ()=>loop.stop();
  },[active,reduced,saving,position]);
  return <Animated.View pointerEvents="none" accessible={false} style={[styles.background,{transform:[{translateX:position.interpolate({inputRange:[0,1],outputRange:[-35,35]})},{translateY:position.interpolate({inputRange:[0,1],outputRange:[-20,20]})}]}]}>
    <LinearGradient colors={['#263725','#111a1b','#24293b']} start={{x:0,y:0}} end={{x:1,y:1}} style={StyleSheet.absoluteFill}/>
  </Animated.View>;
}
const styles=StyleSheet.create({background:{position:'absolute',top:-70,left:-70,right:-70,bottom:-70,opacity:.65}});

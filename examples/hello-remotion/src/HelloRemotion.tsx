import React from 'react';
import {AbsoluteFill, interpolate, useCurrentFrame} from 'remotion';

export const HelloRemotion: React.FC = () => {
  const frame = useCurrentFrame();
  const x = interpolate(frame, [0, 239], [-500, 1920], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const opacity = interpolate(frame, [0, 20, 220, 239], [0, 1, 1, 0], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});

  return (
    <AbsoluteFill style={{background: '#101827', color: 'white', justifyContent: 'center', alignItems: 'center', fontFamily: 'Arial, sans-serif'}}>
      <div style={{fontSize: 78, fontWeight: 800, letterSpacing: -2, opacity}}>Universal Render Cloud</div>
      <div style={{fontSize: 32, color: '#99f6e4', marginTop: 24, opacity}}>Remotion smoke test · 8 seconds · 30 FPS</div>
      <div style={{position: 'absolute', top: 0, left: x, width: 24, height: 24, borderRadius: 9999, background: '#2dd4bf'}} />
    </AbsoluteFill>
  );
};

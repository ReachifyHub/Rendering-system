import React from 'react';
import {Composition, registerRoot} from 'remotion';

const Hello = () => (
  <div style={{flex: 1, background: '#08111f', color: '#f8fafc', display: 'flex', alignItems: 'center', justifyContent: 'center', flexDirection: 'column', fontFamily: 'Arial, sans-serif'}}>
    <div style={{fontSize: 82, fontWeight: 800}}>Universal Render Cloud</div>
    <div style={{fontSize: 32, color: '#78e6c4', marginTop: 24}}>Remotion is rendering successfully.</div>
  </div>
);

const Root = () => <Composition id="HelloURC" component={Hello} durationInFrames={240} fps={30} width={1920} height={1080} />;
registerRoot(Root);

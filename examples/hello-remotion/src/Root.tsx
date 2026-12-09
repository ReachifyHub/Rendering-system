import React from 'react';
import {Composition} from 'remotion';
import {HelloRemotion} from './HelloRemotion';

export const Root: React.FC = () => (
  <Composition
    id="Main"
    component={HelloRemotion}
    durationInFrames={240}
    fps={30}
    width={1920}
    height={1080}
  />
);

import React from 'react';
import { View, Text, StyleSheet } from 'react-native';
import Svg, { Rect, Line, Ellipse, Circle, Text as SvgText, G } from 'react-native-svg';
import { ContourPlane2D, ContourEllipseSpec } from '../types';
import { theme } from '../constants/theme';

interface ContourPlot2DProps {
  plane: ContourPlane2D;
}

const WIDTH = 300;
const HEIGHT = 185;
const PAD_L = 42;
const PAD_R = 14;
const PAD_T = 14;
const PAD_B = 28;
const PLOT_W = WIDTH - PAD_L - PAD_R;
const PLOT_H = HEIGHT - PAD_T - PAD_B;

// 68% and 95% 2D Gaussian ellipse radii factors
const SIGMA_68 = 1.515;
const SIGMA_95 = 2.448;

function computeEllipseGeometry(
  spec: ContourEllipseSpec,
  xRange: [number, number],
  yRange: [number, number],
  scaleFactor: number
) {
  const sxSpan = Math.max(1e-6, xRange[1] - xRange[0]);
  const sySpan = Math.max(1e-6, yRange[1] - yRange[0]);
  const cx = PAD_L + ((spec.x - xRange[0]) / sxSpan) * PLOT_W;
  const cy = PAD_T + PLOT_H - ((spec.y - yRange[0]) / sySpan) * PLOT_H;

  // Convert covariance matrix into pixel coordinates (note y-axis inverted in SVG)
  const px = (spec.sx / sxSpan) * PLOT_W;
  const py = (spec.sy / sySpan) * PLOT_H;
  const covXY = -spec.rho * px * py;
  const a = px * px;
  const b = py * py;
  const trace = a + b;
  const diff = a - b;
  const disc = Math.sqrt(Math.max(0, diff * diff + 4 * covXY * covXY));
  const lam1 = Math.max(1, (trace + disc) / 2);
  const lam2 = Math.max(1, (trace - disc) / 2);
  const rx = Math.sqrt(lam1) * scaleFactor;
  const ry = Math.sqrt(lam2) * scaleFactor;
  const angleRad = 0.5 * Math.atan2(2 * covXY, diff);
  const angleDeg = (angleRad * 180) / Math.PI;
  return { cx, cy, rx, ry, angleDeg };
}

export const ContourPlot2D: React.FC<ContourPlot2DProps> = ({ plane }) => {
  const { x_range, y_range, paper, references } = plane;
  const allSpecs = [...references, paper];

  return (
    <View style={styles.container}>
      <Text style={styles.title}>{plane.title}</Text>
      <Svg width="100%" height={HEIGHT} viewBox={`0 0 ${WIDTH} ${HEIGHT}`}>
        <Rect
          x={PAD_L}
          y={PAD_T}
          width={PLOT_W}
          height={PLOT_H}
          fill="#0b1120"
          stroke="#334155"
          strokeWidth={1}
        />

        {/* Midpoint gridlines */}
        <Line
          x1={PAD_L + PLOT_W / 2}
          y1={PAD_T}
          x2={PAD_L + PLOT_W / 2}
          y2={PAD_T + PLOT_H}
          stroke="#1e293b"
          strokeDasharray="3,3"
          strokeWidth={1}
        />
        <Line
          x1={PAD_L}
          y1={PAD_T + PLOT_H / 2}
          x2={PAD_L + PLOT_W}
          y2={PAD_T + PLOT_H / 2}
          stroke="#1e293b"
          strokeDasharray="3,3"
          strokeWidth={1}
        />

        {/* Reference and Paper 95% + 68% contours */}
        {allSpecs.map((spec, idx) => {
          const g95 = computeEllipseGeometry(spec, x_range, y_range, SIGMA_95);
          const g68 = computeEllipseGeometry(spec, x_range, y_range, SIGMA_68);
          return (
            <G key={`${spec.name}-${idx}`}>
              <Ellipse
                cx={g95.cx}
                cy={g95.cy}
                rx={g95.rx}
                ry={g95.ry}
                transform={`rotate(${g95.angleDeg}, ${g95.cx}, ${g95.cy})`}
                fill={spec.color}
                fillOpacity={0.14}
                stroke={spec.color}
                strokeOpacity={0.55}
                strokeWidth={1}
                strokeDasharray="3,2"
              />
              <Ellipse
                cx={g68.cx}
                cy={g68.cy}
                rx={g68.rx}
                ry={g68.ry}
                transform={`rotate(${g68.angleDeg}, ${g68.cx}, ${g68.cy})`}
                fill={spec.color}
                fillOpacity={0.28}
                stroke={spec.color}
                strokeWidth={1.6}
              />
              <Circle cx={g68.cx} cy={g68.cy} r={3} fill={spec.color} />
            </G>
          );
        })}

        {/* Axis labels */}
        <SvgText x={PAD_L} y={HEIGHT - 8} fill="#94a3b8" fontSize="9">
          {String(x_range[0])}
        </SvgText>
        <SvgText x={PAD_L + PLOT_W / 2} y={HEIGHT - 6} fill="#e2e8f0" fontSize="10" textAnchor="middle">
          {plane.x_label}
        </SvgText>
        <SvgText x={PAD_L + PLOT_W} y={HEIGHT - 8} fill="#94a3b8" fontSize="9" textAnchor="end">
          {String(x_range[1])}
        </SvgText>
        <SvgText x={PAD_L - 5} y={PAD_T + 8} fill="#94a3b8" fontSize="9" textAnchor="end">
          {String(y_range[1])}
        </SvgText>
        <SvgText x={PAD_L - 5} y={PAD_T + PLOT_H / 2 + 3} fill="#e2e8f0" fontSize="10" textAnchor="end">
          {plane.y_label}
        </SvgText>
        <SvgText x={PAD_L - 5} y={PAD_T + PLOT_H} fill="#94a3b8" fontSize="9" textAnchor="end">
          {String(y_range[0])}
        </SvgText>
      </Svg>

      {/* Legend */}
      <View style={styles.legendRow}>
        {allSpecs.map((spec, idx) => (
          <View key={`leg-${idx}`} style={styles.legendItem}>
            <View style={[styles.dot, { backgroundColor: spec.color }]} />
            <Text style={styles.legendText}>{spec.name}</Text>
          </View>
        ))}
      </View>
    </View>
  );
};

const styles = StyleSheet.create({
  container: {
    marginTop: 10,
    backgroundColor: '#0f172a',
    borderRadius: 8,
    padding: 8,
    borderWidth: 1,
    borderColor: theme.colors.surfaceBorder,
  },
  title: {
    color: theme.colors.text,
    fontSize: 12,
    fontWeight: '600',
    marginBottom: 4,
  },
  legendRow: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    gap: 10,
    marginTop: 4,
  },
  legendItem: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 4,
  },
  dot: {
    width: 8,
    height: 8,
    borderRadius: 4,
  },
  legendText: {
    color: theme.colors.textMuted,
    fontSize: 11,
  },
});

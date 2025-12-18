import api from './api';
import { User, UserProfile, ApiResponse } from '../types';

export const userService = {
  async getUserById(id: string): Promise<User> {
    const response = await api.get<ApiResponse<User>>(`/users/${id}`);
    return response.data.data!;
  },

  async getUserByAuthId(authId: string): Promise<User> {
    const response = await api.get<ApiResponse<User>>(`/users/auth/${authId}`);
    return response.data.data!;
  },

  async updateUser(id: string, data: Partial<User>): Promise<User> {
    const response = await api.put<ApiResponse<User>>(`/users/${id}`, data);
    return response.data.data!;
  },

  async getProfile(userId: string): Promise<UserProfile> {
    const response = await api.get<ApiResponse<UserProfile>>(`/users/${userId}/profile`);
    return response.data.data!;
  },

  async updateProfile(userId: string, data: Partial<UserProfile>): Promise<UserProfile> {
    const response = await api.put<ApiResponse<UserProfile>>(`/users/${userId}/profile`, data);
    return response.data.data!;
  },

  async updateAvatar(userId: string, avatarUrl: string): Promise<UserProfile> {
    const response = await api.put<ApiResponse<UserProfile>>(
      `/users/${userId}/profile/avatar`,
      null,
      { params: { avatarUrl } }
    );
    return response.data.data!;
  },
};
